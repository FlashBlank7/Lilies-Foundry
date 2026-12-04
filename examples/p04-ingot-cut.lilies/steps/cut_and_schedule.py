"""Offline computational portions of banger14, with the package's physical ledger and review adapter."""
import csv
import json
import logging
import math
import re
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping
from copy import copy
from dataclasses import MISSING, asdict, dataclass, field, fields
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from itertools import combinations
from numbers import Integral, Real
from pathlib import Path
from typing import Callable, Dict, List, Optional, Set, Union, get_args, get_origin

import pandas as pd

TZ8 = timezone(timedelta(hours=8))
logger = logging.getLogger(__name__)


def Field(default=..., *, default_factory=MISSING, description="", gt=None, ge=None, allow_inf_nan=True):
    return field(default=MISSING if default is ... else default, default_factory=default_factory,
                 metadata=dict(description=description, gt=gt, ge=ge, allow_inf_nan=allow_inf_nan))


def model_validator(*, mode):
    if mode != "after":
        raise ValueError("Only after-validation is supported")

    def register(method):
        method._after_validation = True
        return method
    return register


def _integer(value):
    if isinstance(value, Integral):
        return int(value)
    if isinstance(value, str):
        match = re.fullmatch(r"([+-]?[0-9]+(?:_[0-9]+)*)(?:\.0+)?", value.strip())
        if match:
            return int(match[1])
    elif isinstance(value, Decimal) and value.is_finite() and value == value.to_integral_value():
        return int(value)
    elif isinstance(value, Real) and -(2**63) < value < 2**63 and value == int(value):
        return int(value)
    raise ValueError("expected an integer")


def _coerce(annotation, value):
    origin = get_origin(annotation)
    args = get_args(annotation)
    if origin is Union and len(args) == 2 and type(None) in args:
        inner = next(arg for arg in args if arg is not type(None))
        return None if value is None else _coerce(inner, value)
    if origin is list and isinstance(value, (list, tuple)):
        return [_coerce(args[0], item) for item in value]
    if (annotation is dict or origin is dict) and isinstance(value, Mapping):
        if not args:
            return dict(value)
        return {_coerce(args[0], k): _coerce(args[1], v) for k, v in value.items()}
    if isinstance(annotation, type) and issubclass(annotation, BaseModel):
        if isinstance(value, annotation):
            return value
        if isinstance(value, Mapping):
            return annotation(**value)
    if isinstance(value, bytes) or (annotation is str and isinstance(value, bytearray)):
        value = value.decode("utf8")
    if annotation is str and isinstance(value, str):
        return str(value)
    if annotation is int:
        return _integer(value)
    if annotation is float:
        if isinstance(value, (Real, Decimal)):
            return float(value)
        if isinstance(value, str):
            # Numeric table cells may use separators. Keep the wire format ASCII.
            number = value.strip() if "_" not in value else value
            if (number.isascii() and not number.startswith("_") and not number.endswith("_")
                    and "__" not in number and not any(c.isspace() for c in number)):
                return float(number.replace("_", ""))
    if annotation is bool:
        if isinstance(value, str):
            token = value.lower()
            if token in ("true", "1", "on", "yes", "t", "y"):
                return True
            if token in ("false", "0", "off", "no", "f", "n"):
                return False
        elif isinstance(value, (Real, Decimal)) and value in (0, 1):
            return bool(value)
    raise ValueError(f"expected {annotation}, got {value!r}")


class BaseModel:
    """The table DTOs accept named columns, ignoring unrelated input columns."""

    def __init_subclass__(cls):
        super().__init_subclass__()
        dataclass(init=False)(cls)
        cls.model_fields = {f.name: f for f in fields(cls)}
        cls._validators = tuple(method for method in vars(cls).values()
                                if getattr(method, "_after_validation", False))

    def __init__(self, **values):
        for name, spec in self.model_fields.items():
            if name in values:
                try:
                    value = _coerce(spec.type, values[name])
                    limits = spec.metadata
                    if value is not None:
                        if limits.get("allow_inf_nan") is False and not math.isfinite(value):
                            raise ValueError("expected a finite number")
                        if limits.get("gt") is not None and not value > limits["gt"]:
                            raise ValueError(f"expected a value above {limits['gt']}")
                        if limits.get("ge") is not None and not value >= limits["ge"]:
                            raise ValueError(f"expected a value at least {limits['ge']}")
                except (ValueError, OverflowError) as exc:
                    raise ValueError(f"{type(self).__name__}.{name}: {exc}") from exc
            elif spec.default_factory is not MISSING:
                value = spec.default_factory()
            elif spec.default is not MISSING:
                value = spec.default
            else:
                raise ValueError(f"{type(self).__name__}.{name}: required field")
            setattr(self, name, value)
        for validate in self._validators:
            validate(self)

    def model_dump(self, *, exclude=()):
        result = asdict(self)
        for name in exclude:
            result.pop(name, None)
        return result

    def model_copy(self, *, update):
        result = copy(self)
        result.__dict__.update(update)
        return result


class EquipmentConfig(BaseModel):
    """设备约束"""
    # 七/九工位反截机
    multi_station_seg_min: float = Field(360.0, description="七/九工位最小段长(mm)")
    multi_station_seg_max: float = Field(950.0, description="七/九工位最大段长(mm)")
    multi_station_max_segs: int = Field(6, description="七/九工位最大段数")
    multi_station_max_segs_old: int = Field(8, description="老棒最大段数")
    # 单工位反截机
    single_station_seg_max: float = Field(1300.0, description="单工位最大段长(mm)")
    single_station_max_segs: int = Field(99, description="单工位段数(无实际限制)")
    # 等径长度阈值：大于此值走单工位，否则走七/九工位
    single_station_threshold: float = Field(950.0, description="等径长度>此值走单工位(mm)")


class CuttingConfig(BaseModel):
    """切割约束"""
    max_short_segments: int = Field(1, description="非整棒段数上限")
    max_short_segments_special: int = Field(2, description="特殊情况(避开断)上限")
    diameter_diff_max: float = Field(2.5, description="直径差上限(mm)")
    auto_glue_min_length: float = Field(270.0, description="自动粘棒最小长度(mm)")
    min_usable_short: float = Field(60.0, description="最小可用短棒长度(mm)")
    kerf_loss: float = Field(2.0, description="每刀锯切损耗(mm)")
    avoid_cut_length_min: float = Field(600.0, description="避开断长度下限(mm)")
    avoid_cut_length_max: float = Field(790.0, description="避开断长度上限(mm)")
    # 评分权重
    score_whole_bar: float = Field(1000.0, description="评分: 每根整棒得分")
    score_effective_fill: float = Field(500.0, description="评分: 有效满足得分")
    score_short_penalty: float = Field(200.0, description="评分: 短棒扣分")
    score_pairable_bonus: float = Field(100.0, description="评分: 可配对加分")
    score_avoid_cut_penalty: float = Field(50.0, description="评分: 避开断短棒扣分")


class SchedulingConfig(BaseModel):
    """排产调度总配置"""
    equipment: EquipmentConfig = Field(default_factory=EquipmentConfig)
    cutting: CuttingConfig = Field(default_factory=CuttingConfig)
    # 库龄相关
    storage_age_timeout_hours: int = Field(6, description="库龄超时门槛(h)")
    cut_and_pair_timeout_hours: int = Field(12, description="截断配棒超时门槛(h)")


DEFAULT_CONFIG = SchedulingConfig()

class FilterRule(BaseModel):
    StorageLocation: Optional[str] = Field(None, description="库位")
    Specification: Optional[str] = Field(None, description="规格")
    Model: Optional[str] = Field(None, description="型号")
    Grade: Optional[str] = Field(None, description="品级")
    ElectricalStatus: Optional[str] = Field(None, description="电性能状态")
    ContourStatus: Optional[str] = Field(None, description="轮廓检测")
    DiameterDifference: Optional[float] = Field(None, description="直径差(mm)")
    InternalParameterStatus: Optional[str] = Field(None, description="内参状态 (忽略)")
    StorageAgeTimeoutHours: Optional[int] = Field(None, description="超时库龄(h)")
    FinishedProductTolerance: Optional[float] = Field(None, description="成品目标长度允许上限(mm)")
    FinishedProductTolerance2: Optional[float] = Field(None, description="成品目标长度允许下限(mm)")
    CutLengthThreshold: Optional[float] = Field(None, description="强制开断长度(mm)")
    CutAndPairTimeoutHours: int = Field(12, description="开断超时库龄(h)")
    AutoGlueMinLength: Optional[float] = Field(None, description="自动粘棒最小长度(mm)")


class InventoryBar(BaseModel):
    CrystalBarNo: str = Field(..., description="晶棒编号")
    IsVirtualWarehouseBar: int = Field(0, description="是否虚拟库")
    ProductCode: Optional[str] = Field(None)
    ProductName: Optional[str] = Field(None)
    StorageLocation: Optional[str] = Field(None)
    Specification: Optional[str] = Field(None)
    Model: Optional[str] = Field(None)
    Grade: Optional[str] = Field(None)
    Length: float = Field(..., gt=0)
    StockInTime: Optional[str] = Field(None)
    ElectricalStatus: Optional[str] = Field(None)
    ContourStatus: Optional[str] = Field(None)
    ADiameter: Optional[float] = Field(None)
    BDiameter: Optional[float] = Field(None)
    InternalParameterStatus: Optional[str] = Field(None)
    TraceOrderNo: Optional[str] = Field(None)
    ExperimentOrderNo: Optional[str] = Field(None)
    IsLocked: int = Field(0)
    IsLockedReason: Optional[str] = Field(None)
    RawDiaA: Optional[float] = Field(None, description="对应毛棒最大直径(无自身直径时代替)")
    RawDiaB: Optional[float] = Field(None, description="对应毛棒最小直径(无自身直径时代替)")


class MatchRequest(BaseModel):
    FilterRules: List[FilterRule] = Field(...)
    InventoryDataList: List[InventoryBar] = Field(...)


class PairItem(BaseModel):
    TaskId: str; CrystalBarNo1: str; CrystalBarNo2: str
    ProductCode: Optional[str] = None; ProductName: Optional[str] = None
    StorageLocation: Optional[str] = None; Specification: Optional[str] = None
    Model: Optional[str] = None; Grade: Optional[str] = None
    Length1: float; Length2: float; TotalLength: float
    StockInTime1: Optional[str] = None; StockInTime2: Optional[str] = None
    IsOneCutMultipleBar1: int = 0; IsOneCutMultipleBar2: int = 0
    IsLocked: int = 0; TraceOrderNo: Optional[str] = None
    ExperimentOrderNo: Optional[str] = None; IsAutoGlue: int = 0
    ADiameter1: Optional[float] = None; BDiameter1: Optional[float] = None
    ADiameter2: Optional[float] = None; BDiameter2: Optional[float] = None
    Iswarehouse1: int = 0; Iswarehouse2: int = 0


class UnmatchedRodItem(BaseModel):
    TaskId: str = Field(...)
    CrystalBarNo: str = Field(...)
    ProductCode: Optional[str] = Field(None)
    ProductName: Optional[str] = Field(None)
    StorageLocation: Optional[str] = Field(None)
    Specification: Optional[str] = Field(None)
    Model: Optional[str] = Field(None)
    Grade: Optional[str] = Field(None)
    Length: float = Field(...)
    StockInTime: Optional[str] = Field(None)
    IsLocked: int = Field(0)
    TraceOrderNo: Optional[str] = Field(None)
    ExperimentOrderNo: Optional[str] = Field(None)
    remarks: str = Field("")

class ProductionOrder(BaseModel):
    """排产单"""
    OrderNo: str = Field(..., description="机加排产单单号, e.g. 202604ZW001")
    Specification: str = Field(..., description="产品规格: 210T/G12/211N/210S")
    PNType: str = Field("N", description="PN型")
    LengthMin: float = Field(..., gt=0, description="成品长度下限(mm)")
    LengthMax: float = Field(..., gt=0, description="成品长度上限(mm)")
    WholeBarCount: int = Field(0, ge=0, description="整棒需求数")
    PairBarCount: int = Field(0, ge=0, description="配棒需求数")
    ForcePriority: bool = Field(False, description="是否强制优先")
    LockReason: Optional[str] = Field(None, description="锁定原因, / 或 NULL 表示无")

    @model_validator(mode="after")
    def check_range(self):
        if self.LengthMin >= self.LengthMax:
            raise ValueError(f"LengthMin({self.LengthMin}) must < LengthMax({self.LengthMax})")
        return self


# ================================================================
# 毛棒
# ================================================================

class RawBar(BaseModel):
    """毛棒"""
    BarCode: str = Field(..., description="毛棒编码")
    TotalLength: float = Field(..., gt=0, description="实际划线长度(mm)，取min(等径长度,无位错长度)")
    ProductCode: Optional[str] = Field(None, description="产品代码")
    ProductName: Optional[str] = Field(None, description="产品描述")
    Specification: str = Field(..., description="规格: G12/210T/211N/210S")
    LockReason: Optional[str] = Field(None, description="锁定原因")
    DislocationFreeLength: Optional[float] = Field(None, description="无位错长度(mm)")
    MmaxDiameter: Optional[float] = Field(None, description="毛棒最大直径(mm)")
    MminDiameter: Optional[float] = Field(None, description="毛棒最小直径(mm)")
    OxygenZones: Optional[List[dict]] = Field(None, description="氧含量分区 [{start, end, type, avg_prob}, ...]")


# ================================================================
# 划线结果
# ================================================================

class CuttingSegment(BaseModel):
    """一个切割段"""
    SegIndex: int = Field(..., description="段序号(从1开始)")
    SegLength: float = Field(..., description="段长(mm)")
    SegType: str = Field(..., description="whole=整棒 / short=短棒 / waste=废料")
    TargetOrderNo: Optional[str] = Field(None, description="目标排产单号(整棒时)")


class RawBarCuttingPlan(BaseModel):
    """单根毛棒的划线方案"""
    RawBarCode: str = Field("", description="毛棒编码")
    Specification: str = Field("", description="规格")
    TotalLength: float = Field(0, description="毛棒总长(mm)")
    PlanType: str = Field("", description="one_mark / two_mark / three_mark")
    OrderNosUsed: List[str] = Field(default_factory=list, description="涉及的排产单")
    Segments: List[CuttingSegment] = Field(default_factory=list, description="切割段列表")
    WholeCount: int = Field(0, description="整棒数")
    ShortCount: int = Field(0, description="短棒数")
    WasteLength: float = Field(0, description="废料长度(mm)")
    Score: float = Field(0, description="方案评分")
    EquipmentType: str = Field("multi_station", description="设备类型")


# ================================================================
# 排产达成
# ================================================================

class OrderFulfillment(BaseModel):
    """单个排产单达成情况"""
    OrderNo: str
    Specification: str
    LengthRange: str = Field("", description="e.g. 830-850")
    ForcePriority: bool = False
    WholeBarDemand: int = 0
    WholeBarAllocated: int = 0
    PairBarDemand: int = 0
    PairBarAllocated: int = 0
    WholeFulfillmentRate: float = 0
    PairFulfillmentRate: float = 0
    OverallFulfillmentRate: float = 0


# ================================================================
# 排产总结果
# ================================================================

class SchedulingResult(BaseModel):
    """排产调度总结果（键名与 Book1 立库块一致：pairs / unmatchedrod）"""
    TaskId: str = ""
    Timestamp: str = ""
    # 划线
    CuttingPlans: List[RawBarCuttingPlan] = Field(default_factory=list)
    # 配棒(复用v5输出)
    pairs: List[PairItem] = Field(default_factory=list, description="配对结果")
    unmatchedrod: List[UnmatchedRodItem] = Field(default_factory=list, description="未匹配短棒")
    # 达成
    Fulfillments: List[OrderFulfillment] = Field(default_factory=list)
    # 汇总统计
    TotalRawBarsUsed: int = 0
    TotalRawBarsAvailable: int = 0
    TotalWholeProduced: int = 0
    TotalShortsProduced: int = 0
    TotalPairsFormed: int = 0
    OverallFulfillmentRate: float = 0


# ================================================================
# 请求 / 响应
# ================================================================

class SchedulingRequest(BaseModel):
    """排产调度请求"""
    Orders: List[ProductionOrder] = Field(..., description="排产单列表")
    RawBars: List[RawBar] = Field(..., description="毛棒列表")
    InventoryBars: List[InventoryBar] = Field(default_factory=list, description="立库库存(短棒)")


class SchedulingResponse(BaseModel):
    """排产调度响应（内部格式）"""
    message: str
    data: SchedulingResult
    success: bool
    timestamp: str
    code: int


# ================================================================
# Book1 格式（MES对接）— 输入模型
# ================================================================

class SchedulingRule(BaseModel):
    """排产单规则（Book1格式）"""
    Schedulingnumber: str = Field(..., description="排产单编号")
    MandatoryPriority: str = Field("否", description="是否强制优先级: 是/否")
    Specification: str = Field(..., description="产品规格: G10/G12/210T/211N")
    Model: str = Field("N", description="P/N型号")
    Grade: Optional[str] = Field(None, description="品级: A/B")
    ElectricalStatus: Optional[str] = Field(None, description="电性能状态")
    ContourStatus: Optional[str] = Field(None, description="轮廓检测")
    DiameterDifference: Optional[float] = Field(None, description="直径差(mm)")
    InternalParameterStatus: Optional[str] = Field(None, description="内参状态")
    StorageAgeTimeoutHours: Optional[int] = Field(None, description="超时库龄时长(h)")
    FinishedProductTolerance: float = Field(..., description="成品上限范围(mm)")
    FinishedProductTolerance2: float = Field(..., description="成品下限范围(mm)")
    CutLengthThreshold: Optional[float] = Field(None, description="开断长度(mm)")
    CutAndPairTimeoutHours: int = Field(12, description="开段超时库龄时间(h)")
    AutoGlueMinLength: Optional[float] = Field(None, description="自动粘棒长度(mm)")
    IsLockedReason: Optional[str] = Field(None, description="锁定原因")
    WholeStickNum: int = Field(0, description="整棒数")
    MatchingRodNum: int = Field(0, description="配棒数")


class EquipmentCuttingRule(BaseModel):
    """设备开段规则（Book1格式）"""
    JDEquipmentNumber: str = Field(..., description="截断设备号: 单刀/七刀/九刀")
    MinEqualDiameterLength: float = Field(0, description="最小等径长度(mm)")
    MaxEqualDiameterLength: float = Field(0, description="最大等径长度(mm)")
    DrawLineNum: int = Field(5, description="划线段数")
    WastageLength: Optional[float] = Field(None, ge=0, allow_inf_nan=False, description="每段损失长度(mm)，不传时使用系统默认值")


class RawBarInventoryItem(BaseModel):
    """毛棒库存（Book1格式）"""
    MCrystalBarNo: str = Field(..., description="毛棒编码")
    MProductCode: Optional[str] = Field(None, description="毛棒产品代码")
    MSpecification: Optional[str] = Field(None, description="毛棒产品规格: G12/210T/211N")
    MModel: Optional[str] = Field(None, description="毛棒型号: P/N 等")
    MProductName: Optional[str] = Field(None, description="毛棒产品名称")
    MStorageLocation: Optional[str] = Field(None, description="毛棒库位")
    MmaxDiameter: Optional[float] = Field(None, description="毛棒最大直径")
    MminDiameter: Optional[float] = Field(None, description="毛棒最小直径")
    EqualDiameterLength: float = Field(..., description="等径长度(mm)")
    DislocationFreeLength: Optional[float] = Field(None, description="无位错长度(mm)")
    IsLockedReason: Optional[str] = Field(None, description="锁定原因")

class ResponseData(BaseModel):
    Task: str = Field(...)
    pairs: List[PairItem] = Field(default_factory=list)
    unmatchedrod: List[UnmatchedRodItem] = Field(default_factory=list)


class MatchResponse(BaseModel):
    message: str; data: ResponseData; success: bool; timestamp: str; code: int


# ================================================================
# 3. V4 配棒引擎
# ================================================================

class V4Engine:

    def __init__(self):
        self._cutting_short_ids: Set[str] = set()

    @staticmethod
    def _s(v):
        if v is None: return None
        if pd.isna(v): return None
        if isinstance(v, str): return v.strip() or None
        return v

    @staticmethod
    def _pick(a, b, key):
        return V4Engine._s(a.get(key)) or V4Engine._s(b.get(key))

    def _ckdia(self, a, b, mx):
        """配棒直径匹配逻辑:
        - 划线圆棒与立库棒(AB面已知): 毛棒max-min≤mx 且 立库AB区间⊂毛棒区间
        - 立库棒与立库棒(AB面已知): 长棒A面与短棒B面误差≤mx
        - 立库棒AB面误差>mx: 不与划线圆棒匹配
        - 无直径短棒: 沿用毛棒直径(_raw_dia_A/_raw_dia_B)，只能与立库棒配
        """
        def _safe(v):
            if v is None:
                return 0
            try:
                f = float(v)
                if f != f:
                    return 0
                return f if f > 0 else 0
            except (ValueError, TypeError):
                return 0

        aa, ab = _safe(a.get("ADiameter")), _safe(a.get("BDiameter"))
        ba, bb = _safe(b.get("ADiameter")), _safe(b.get("BDiameter"))
        a_no_dia = (aa <= 0 and ab <= 0)
        b_no_dia = (ba <= 0 and bb <= 0)

        a_is_cut = a.get("_is_cutting_short", False)
        b_is_cut = b.get("_is_cutting_short", False)

        # 无直径短棒处理：沿用毛棒直径，只能与立库棒配
        if a_no_dia or b_no_dia:
            # 无直径棒不能和划线短棒配
            if a_no_dia and b_is_cut:
                return False
            if b_no_dia and a_is_cut:
                return False
            # 尝试用毛棒直径代替
            if a_no_dia:
                raw_a = _safe(a.get("_raw_dia_A"))
                raw_b = _safe(a.get("_raw_dia_B"))
                if raw_a > 0 and raw_b > 0:
                    if abs(raw_a - raw_b) > mx:
                        return False
                    aa, ab = max(raw_a, raw_b), min(raw_a, raw_b)
                else:
                    return False
            if b_no_dia:
                raw_a = _safe(b.get("_raw_dia_A"))
                raw_b = _safe(b.get("_raw_dia_B"))
                if raw_a > 0 and raw_b > 0:
                    if abs(raw_a - raw_b) > mx:
                        return False
                    ba, bb = max(raw_a, raw_b), min(raw_a, raw_b)
                else:
                    return False

        if a_is_cut or b_is_cut:
            if a_is_cut:
                cut_bar = a
                inv_a, inv_b = ba, bb
            else:
                cut_bar = b
                inv_a, inv_b = aa, ab
            cut_max = _safe(cut_bar.get("ADiameter"))
            cut_min = _safe(cut_bar.get("BDiameter"))
            if cut_max > 0 and cut_min > 0:
                cut_max, cut_min = max(cut_max, cut_min), min(cut_max, cut_min)
            if cut_max <= 0 or cut_min <= 0:
                return False
            if inv_a <= 0 and inv_b <= 0:
                return False
            if inv_a > 0 and inv_b > 0 and abs(inv_a - inv_b) > mx:
                return False
            if cut_max - cut_min > mx:
                return False
            inv_vals = [v for v in (inv_a, inv_b) if v > 0]
            if min(inv_vals) < cut_min or max(inv_vals) > cut_max:
                return False
            return True
        else:
            # 立库棒与立库棒: 预检查自身AB面误差
            if aa > 0 and ab > 0 and abs(aa - ab) > mx:
                return False
            if ba > 0 and bb > 0 and abs(ba - bb) > mx:
                return False
            a_len = a.get("Length", 0) or 0
            b_len = b.get("Length", 0) or 0
            if a_len > b_len:
                long_a_dia = aa if aa > 0 else ab
                short_b_dia = bb if bb > 0 else ba
                if long_a_dia <= 0 or short_b_dia <= 0:
                    return False
                return abs(long_a_dia - short_b_dia) <= mx
            elif a_len < b_len:
                long_a_dia = ba if ba > 0 else bb
                short_b_dia = ab if ab > 0 else aa
                if long_a_dia <= 0 or short_b_dia <= 0:
                    return False
                return abs(long_a_dia - short_b_dia) <= mx
            else:
                dir1_ok, dir2_ok = False, False
                la_dia = aa if aa > 0 else ab
                sb_dia = bb if bb > 0 else ba
                if la_dia > 0 and sb_dia > 0:
                    dir1_ok = abs(la_dia - sb_dia) <= mx
                la_dia2 = ba if ba > 0 else bb
                sb_dia2 = ab if ab > 0 else aa
                if la_dia2 > 0 and sb_dia2 > 0:
                    dir2_ok = abs(la_dia2 - sb_dia2) <= mx
                return dir1_ok or dir2_ok

    def _filter_subset(self, bars: List[InventoryBar], rule: FilterRule, global_used: Set[str], tid: str, rule_idx: int, base_time_for_age: datetime = None):
        # ========== 空值弥补与向后兼容策略 ==========
        # 上游可能传入 None/NULL 值或旧版公差格式，需要转换为算法可执行的默认值
        # 防止因上游非法值导致运行报错，并保持向后兼容性

        # 处理旧版公差格式向后兼容
        # 旧版: FinishedProductTolerance = 3 (表示 ±3mm 公差)
        # 新版: FinishedProductTolerance = 上限, FinishedProductTolerance2 = 下限
        # 检测条件: FinishedProductTolerance < 50 且 FinishedProductTolerance2 is None
        if (rule.FinishedProductTolerance is not None and
            rule.FinishedProductTolerance2 is None and
            isinstance(rule.FinishedProductTolerance, (int, float)) and
            rule.FinishedProductTolerance < 50):
            # 检测到旧版公差格式
            tolerance = rule.FinishedProductTolerance
            # 使用 CutLengthThreshold 作为目标长度，如果未设置则使用默认 788
            target_length = rule.CutLengthThreshold if rule.CutLengthThreshold is not None and rule.CutLengthThreshold > 0 else 788.0
            rule.FinishedProductTolerance2 = target_length - tolerance  # 下限
            rule.FinishedProductTolerance = target_length + tolerance  # 上限
            logger.info(f"[{tid}][规则{rule_idx}] 检测到旧版公差格式，已转换: ±{tolerance} → [{rule.FinishedProductTolerance2}, {rule.FinishedProductTolerance}]")

        # FinishedProductTolerance 和 FinishedProductTolerance2 不应为空（必填字段）
        # 但为保险起见，如果为空则使用安全默认值 [785, 791]
        if rule.FinishedProductTolerance is None:
            rule.FinishedProductTolerance = 791.0
            logger.warning(f"[{tid}][规则{rule_idx}] FinishedProductTolerance 为空，使用默认值 791.0")
        if rule.FinishedProductTolerance2 is None:
            rule.FinishedProductTolerance2 = 785.0
            logger.warning(f"[{tid}][规则{rule_idx}] FinishedProductTolerance2 为空，使用默认值 785.0")

        # AutoGlueMinLength 不应为空（必填字段）
        # 如果为空则使用安全默认值 270.0
        if rule.AutoGlueMinLength is None:
            rule.AutoGlueMinLength = 270.0
            logger.warning(f"[{tid}][规则{rule_idx}] AutoGlueMinLength 为空，使用默认值 270.0")

        # CutLengthThreshold 允许为空，如果为空则设为 0（表示不启用强制截断）
        if rule.CutLengthThreshold is None:
            rule.CutLengthThreshold = 0.0

        # StorageAgeTimeoutHours 允许为空，如果为空则设为 6（小时）
        if rule.StorageAgeTimeoutHours is None:
            rule.StorageAgeTimeoutHours = 6

        # DiameterDifference 如果为空则设为 2.5（mm）
        if rule.DiameterDifference is None:
            rule.DiameterDifference = 2.5

        df = pd.DataFrame([b.model_dump() for b in bars])
        if df.empty:
            return pd.DataFrame(), []

        if global_used:
            prev_len = len(df)
            df = df[~df["CrystalBarNo"].isin(global_used)]
            if len(df) < prev_len:
                logger.debug(f"[{tid}][规则{rule_idx}] 全局去重: 排除 {prev_len - len(df)} 根已用晶棒")

        if df.empty:
            return df, ["无可用库存"]

        n0 = len(df)
        reject_log = []

        df = df.drop_duplicates(subset="CrystalBarNo", keep="first")
        df = df[df["Length"] > 0].copy()
        # 虚拟立库棒保留在候选集中（可参与人工配棒），但后续阶段会限制其用途

        # 先对关键字符串字段做规范化，避免空格、大小写等导致过滤失效
        str_fields = [
            "StorageLocation", "Specification", "Model", "Grade",
            "ElectricalStatus", "ContourStatus", "InternalParameterStatus"
        ]
        for col in str_fields:
            if col in df.columns:
                df[col] = df[col].astype("string").str.strip().replace({"": None})

        def _normalize_spec(value):
            if value is None or (isinstance(value, float) and pd.isna(value)):
                return None
            return str(value).strip().replace(" ", "").replace("　", "").lower()

        def _spec_equal(bar_spec, rule_spec):
            if bar_spec is None or rule_spec is None:
                return False
            bs = _normalize_spec(bar_spec)
            rs = _normalize_spec(rule_spec)
            if not bs or not rs:
                return False
            return bs == rs or bs in rs or rs in bs

        field_map = {
            "StorageLocation": ("库位", "StorageLocation"),
            "Specification": ("规格", "Specification"),
            "Model": ("型号", "Model"),
            "Grade": ("品级", "Grade"),
            "ElectricalStatus": ("电性能", "ElectricalStatus"),
            "ContourStatus": ("轮廓检测", "ContourStatus"),
        }

        for rule_field, (cn, bar_field) in field_map.items():
            val = getattr(rule, rule_field, None)
            if val is not None:
                if isinstance(val, str):
                    val = val.strip()
                prev = len(df)
                if bar_field == "Specification" and isinstance(val, str):
                    df = df[df[bar_field].apply(lambda x: _spec_equal(x, val))]
                else:
                    df = df[df[bar_field] == val]
                diff = prev - len(df)
                if diff > 0:
                    reject_log.append(f"{cn}!={val}淘汰{diff}根")
                # 如果 DataFrame 为空，提前退出循环，避免对空 DataFrame 执行 apply 导致列丢失
                if len(df) == 0:
                    break

        if len(df) == 0:
            return df, reject_log

        def _lock_grp(row):
            if row.get("IsLocked", 0) == 0: return "U"
            reason = row.get("IsLockedReason") or ""
            if isinstance(reason, float) and pd.isna(reason): reason = ""
            return f"L:{str(reason).strip()}"

        df["_lock_grp"] = df.apply(_lock_grp, axis=1)

        def _trace_grp(row):
            t = row.get("TraceOrderNo") or ""
            if isinstance(t, float) and pd.isna(t): t = ""
            return str(t).strip()
        df["_trace_grp"] = df.apply(_trace_grp, axis=1)

        # 使用指定基准时间计算库龄（默认使用当前时间）
        if base_time_for_age is None:
            base_time_for_age = datetime.now()
        df["_t"] = pd.to_datetime(df["StockInTime"], errors="coerce")
        df["_age"] = df["_t"].apply(lambda x: (base_time_for_age-x).total_seconds()/3600 if pd.notna(x) else 0)
        # 经过空值弥补后，StorageAgeTimeoutHours 已确保不为 None
        th = rule.StorageAgeTimeoutHours
        df["_pri"] = df["_age"].apply(lambda x: 100 if x > th else 1)
        df["_sk"] = df["_pri"]*10000 + df["_age"]

        # 标记划线产出短棒（用于直径匹配时区分）
        df["_is_cutting_short"] = df["CrystalBarNo"].isin(self._cutting_short_ids)

        # 标记无自身直径的棒（用于直径匹配时沿用毛棒直径）
        def _safe_dia(v):
            if v is None or (isinstance(v, float) and pd.isna(v)):
                return 0
            try:
                return float(v) if float(v) > 0 else 0
            except (ValueError, TypeError):
                return 0
        df["_no_own_diameter"] = df.apply(
            lambda r: _safe_dia(r.get("ADiameter")) <= 0 and _safe_dia(r.get("BDiameter")) <= 0, axis=1
        )
        # 注入毛棒直径到无直径棒（通过 RawDiaA/RawDiaB 字段传入）
        if "RawDiaA" in df.columns:
            df["_raw_dia_A"] = df["RawDiaA"].apply(_safe_dia)
            df["_raw_dia_B"] = df["RawDiaB"].apply(_safe_dia)
        else:
            df["_raw_dia_A"] = 0
            df["_raw_dia_B"] = 0

        logger.info(f"[{tid}][规则{rule_idx}] 筛选完成: 输入{n0}→资格{len(df)} (优先棒{len(df[df['_pri']==100])}根)")
        return df.reset_index(drop=True), reject_log

    def _greedy(self, pool, used, rule, auto_only=False):
        av = pool[~pool["CrystalBarNo"].isin(used)]
        if len(av) < 2: return [], set()

        T = (rule.FinishedProductTolerance + rule.FinishedProductTolerance2) / 2
        mx = rule.FinishedProductTolerance
        mn = rule.FinishedProductTolerance2
        am = rule.AutoGlueMinLength
        md = rule.DiameterDifference

        recs = av.to_dict("records")
        recs.sort(key=lambda r: r["Length"])

        fs = []
        n = len(recs)

        for i in range(n):
            a = recs[i]
            lo_need = mn - a["Length"]
            hi_need = mx - a["Length"]

            for j in range(n - 1, i, -1):
                b = recs[j]
                if b["Length"] < lo_need: break
                if b["Length"] > hi_need: continue

                # 轮廓不合格则禁止配对
                if a.get("ContourStatus") != "合格" or b.get("ContourStatus") != "合格":
                    continue

                if a.get("Specification") != b.get("Specification"): continue
                if a.get("_lock_grp") != b.get("_lock_grp"): continue
                if a.get("_trace_grp") != b.get("_trace_grp"): continue
                if not self._ckdia(a, b, md): continue

                # 虚拟立库棒不能自动粘胶
                a_virtual = a.get("IsVirtualWarehouseBar", 0) == 1
                b_virtual = b.get("IsVirtualWarehouseBar", 0) == 1
                ia = (a["Length"] >= am and b["Length"] >= am
                      and not a_virtual and not b_virtual)
                if auto_only and not ia: continue

                t = a["Length"] + b["Length"]
                ps = a.get("_pri", 1) + b.get("_pri", 1)
                fs.append((ps, a.get("_age", 0) + b.get("_age", 0),
                           -(abs(t - T)),
                           a["CrystalBarNo"], b["CrystalBarNo"],
                           t, int(ia), a, b))

        fs.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
        pairs, lu = [], set()
        for _, _, _, i1, i2, t, au, a, b in fs:
            if i1 in used or i2 in used or i1 in lu or i2 in lu: continue
            # 较长棒为1棒，较短棒为2棒
            if a["Length"] >= b["Length"]:
                pairs.append({"a": a, "b": b, "total": t, "auto": au,
                              "ca": 0, "cb": 0, "la": a["Length"], "lb": b["Length"]})
            else:
                pairs.append({"a": b, "b": a, "total": t, "auto": au,
                              "ca": 0, "cb": 0, "la": b["Length"], "lb": a["Length"]})
            lu.update([i1, i2])
        return pairs, lu

    @staticmethod
    def _build_sorted_pool(recs, exclude_ids, spec=None):
        pool = [r for r in recs
                if r["CrystalBarNo"] not in exclude_ids
                and (spec is None or r.get("Specification") == spec)]
        pool.sort(key=lambda r: r["Length"])
        lengths = [r["Length"] for r in pool]
        return pool, lengths

    @staticmethod
    def _find_best_in_range(pool, lengths, lo, hi, extra_exclude=None):
        from bisect import bisect_left, bisect_right
        i = bisect_left(lengths, lo)
        j = bisect_right(lengths, hi)
        if i >= j: return None
        best, best_sk = None, -1
        for k in range(i, j):
            r = pool[k]
            if extra_exclude and r["CrystalBarNo"] in extra_exclude:
                continue
            sk = r.get("_sk", 0)
            if sk > best_sk:
                best_sk = sk
                best = r
        return best

    def _cut(self, cp, pp, used, ms, rule):
        T = (rule.FinishedProductTolerance + rule.FinishedProductTolerance2) / 2
        mx = rule.FinishedProductTolerance
        mn = rule.FinishedProductTolerance2
        am = rule.AutoGlueMinLength
        md = rule.DiameterDifference
        pairs, lu = [], set()

        cb_list = cp[~cp["CrystalBarNo"].isin(used)].sort_values("_sk", ascending=False).to_dict("records")
        pp_recs = pp.to_dict("records")

        for cb in cb_list:
            if cb["CrystalBarNo"] in used or cb["CrystalBarNo"] in lu: continue
            L = cb["Length"]
            if L < 2*ms: continue
            spec = cb.get("Specification")

            excl = used | lu | {cb["CrystalBarNo"]}
            pool, lengths = self._build_sorted_pool(pp_recs, excl, spec)
            if len(pool) < 2: continue

            best, bs = None, -1e18

            for p1 in pool:
                p1_len = p1["Length"]
                x_ideal = T - p1_len
                x_lo = max(math.ceil(ms), math.ceil(mn - p1_len))
                x_hi = min(math.floor(L - ms), math.floor(mx - p1_len))
                if x_lo > x_hi: continue

                x = max(x_lo, min(x_hi, round(x_ideal)))
                s2 = L - x

                lo2, hi2 = max(60, mn - s2), mx - s2
                if lo2 > hi2: continue
                p2 = self._find_best_in_range(pool, lengths, lo2, hi2, {p1["CrystalBarNo"]})
                if not p2: continue

                # 母棒和搭档轮廓必须合格
                if cb.get("ContourStatus") != "合格" or p1.get("ContourStatus") != "合格" or p2.get("ContourStatus") != "合格":
                    continue
                # 直径差检查：母棒与每个搭档的四面差 ≤ DiameterDifference
                if not self._ckdia(cb, p1, md) or not self._ckdia(cb, p2, md):
                    continue

                ps = cb.get("_pri",1) + p1.get("_pri",1) + p2.get("_pri",1)
                sc = ps*1000 - abs(x + p1_len - T) - abs(s2 + p2["Length"] - T)
                if sc > bs:
                    bs = sc; best = (x, p1, p2)

            if best:
                x, p1, p2 = best; s2 = L - x
                lu.update([cb["CrystalBarNo"], p1["CrystalBarNo"], p2["CrystalBarNo"]])
                a1 = 1 if x>=am and p1["Length"]>=am and p1.get("ContourStatus")=="合格" and p1.get("IsVirtualWarehouseBar",0)!=1 and cb.get("IsVirtualWarehouseBar",0)!=1 else 0
                a2 = 1 if s2>=am and p2["Length"]>=am and p2.get("ContourStatus")=="合格" and p2.get("IsVirtualWarehouseBar",0)!=1 and cb.get("IsVirtualWarehouseBar",0)!=1 else 0
                pairs.append({"a":cb,"b":p1,"total":round(x+p1["Length"],1),"auto":a1,"ca":1,"cb":0,"la":round(x,1),"lb":round(p1["Length"],1)})
                pairs.append({"a":cb,"b":p2,"total":round(s2+p2["Length"],1),"auto":a2,"ca":1,"cb":0,"la":round(s2,1),"lb":round(p2["Length"],1)})
        return pairs, lu

    def _dcut(self, cp, pp, used, rule):
        T = (rule.FinishedProductTolerance + rule.FinishedProductTolerance2) / 2
        mx = rule.FinishedProductTolerance
        mn = rule.FinishedProductTolerance2
        am = rule.AutoGlueMinLength
        md = rule.DiameterDifference
        pairs, lu = [], set()

        cb_list = cp[~cp["CrystalBarNo"].isin(used)].sort_values("_sk", ascending=False).to_dict("records")
        pp_recs = pp.to_dict("records")

        for cb in cb_list:
            if cb["CrystalBarNo"] in used or cb["CrystalBarNo"] in lu: continue
            L = cb["Length"]
            if L < 180: continue
            spec = cb.get("Specification")

            excl = used | lu | {cb["CrystalBarNo"]}
            pool, lengths = self._build_sorted_pool(pp_recs, excl, spec)
            if len(pool) < 3: continue

            pool_min = lengths[0] if lengths else 0
            pool_max = lengths[-1] if lengths else 0

            best, bs = None, -1e18
            step = 4
            a_max = min(248, int(L) - 120)
            for a in range(60, a_max + 1, step):
                need_a_lo, need_a_hi = mn - a, mx - a
                if pool_max < need_a_lo or pool_min > need_a_hi: continue

                b_max = min(248, int(L) - a - 60)
                for b in range(60, b_max + 1, step):
                    c = L - a - b
                    if c < 60: continue

                    pa = self._find_best_in_range(pool, lengths, need_a_lo, need_a_hi)
                    if not pa: continue

                    excl_b = {pa["CrystalBarNo"]}
                    pb = self._find_best_in_range(pool, lengths, mn-b, mx-b, excl_b)
                    if not pb: continue

                    excl_c = {pa["CrystalBarNo"], pb["CrystalBarNo"]}
                    pc = self._find_best_in_range(pool, lengths, max(60, mn-c), mx-c, excl_c)
                    if not pc: continue

                    # 母棒和三个搭档轮廓都必须合格
                    if (cb.get("ContourStatus") != "合格" or
                        pa.get("ContourStatus") != "合格" or
                        pb.get("ContourStatus") != "合格" or
                        pc.get("ContourStatus") != "合格"):
                        continue
                    # 直径差检查：母棒与每个搭档的四面差 ≤ DiameterDifference
                    if not self._ckdia(cb, pa, md) or not self._ckdia(cb, pb, md) or not self._ckdia(cb, pc, md):
                        continue

                    ps = cb.get("_pri",1) + pa.get("_pri",1) + pb.get("_pri",1) + pc.get("_pri",1)
                    dev = abs(a+pa["Length"]-T) + abs(b+pb["Length"]-T) + abs(c+pc["Length"]-T)
                    sc = ps*1000 - dev
                    if sc > bs:
                        bs = sc; best = (a, b, c, pa, pb, pc)
                        if dev <= 3:
                            break
                else:
                    continue
                break

            if best:
                a, b, c, pa, pb, pc = best
                lu.update([cb["CrystalBarNo"], pa["CrystalBarNo"], pb["CrystalBarNo"], pc["CrystalBarNo"]])
                for seg, pt in [(a,pa),(b,pb),(c,pc)]:
                    au = 1 if seg>=am and pt["Length"]>=am and pt.get("ContourStatus")=="合格" and pt.get("IsVirtualWarehouseBar",0)!=1 and cb.get("IsVirtualWarehouseBar",0)!=1 else 0
                    pairs.append({"a":cb,"b":pt,"total":round(seg+pt["Length"],1),"auto":au,"ca":1,"cb":0,"la":round(seg,1),"lb":round(pt["Length"],1)})
        return pairs, lu

    def _build_unmatched(self, elig, used, rule, tid):
        um = elig[~elig["CrystalBarNo"].isin(used)]
        if len(um) == 0:
            return []

        T = (rule.FinishedProductTolerance + rule.FinishedProductTolerance2) / 2
        mx = rule.FinishedProductTolerance
        mn = rule.FinishedProductTolerance2
        am = rule.AutoGlueMinLength
        items = []

        for _, row in um.iterrows():
            L = row["Length"]
            bid = row["CrystalBarNo"]

            if L > mx:
                remarks = f"超长{L - mx:.0f}MM (上限{mx}), 需截断但无合适伙伴"
            elif L < 60:
                remarks = f"长度{L:.0f}MM<60MM, 低于最小段长"
            elif L < am:
                remarks = f"少{mn - L:.0f}MM (下限{mn}), 低于自动粘棒{am}MM"
            elif row.get("ContourStatus") != "合格":
                cs = self._s(row.get("ContourStatus")) or "未知"
                remarks = f"少{max(0, mn - L):.0f}MM (下限{mn}), 轮廓={cs}"
            elif row.get("_no_own_diameter", False):
                raw_a = row.get("_raw_dia_A") or 0
                raw_b = row.get("_raw_dia_B") or 0
                if raw_a > 0 and raw_b > 0 and abs(raw_a - raw_b) > rule.DiameterDifference:
                    remarks = f"直径未知, 毛棒直径差{abs(raw_a-raw_b):.1f}>{rule.DiameterDifference}MM, 不进入配棒算法"
                else:
                    remarks = "直径未知(沿用毛棒直径), 无合适立库搭档"
            else:
                need = mn - L
                remarks = f"少{max(0, need):.0f}MM (下限{mn})"

            items.append(UnmatchedRodItem(
                TaskId=tid,
                CrystalBarNo=bid,
                ProductCode=self._s(row.get("ProductCode")),
                ProductName=self._s(row.get("ProductName")),
                StorageLocation=self._s(row.get("StorageLocation")),
                Specification=self._s(row.get("Specification")),
                Model=self._s(row.get("Model")),
                Grade=self._s(row.get("Grade")),
                Length=L,
                StockInTime=self._s(row.get("StockInTime")),
                IsLocked=int(row.get("IsLocked", 0)),
                TraceOrderNo=self._s(row.get("TraceOrderNo")),
                ExperimentOrderNo=self._s(row.get("ExperimentOrderNo")),
                remarks=remarks
            ))
        return items

    def _process_single_rule_logic(self, sb: pd.DataFrame, rule: FilterRule, used: Set[str], tid: str, grp_label: str):
        ap, local_used = [], set()
        phase_log = []

        if len(sb) < 2:
            return ap, local_used, phase_log


        # ========== 新增 P0 阶段：强制截断 [CutLengthThreshold, 798] 棒 ==========
        # 经过空值弥补后，CutLengthThreshold 已确保为数值（0.0 表示不启用强制截断）
        if rule.CutLengthThreshold > 0:
            # 筛选长度在 [CutLengthThreshold, 798] 且未使用的晶棒（排除虚拟库棒，不允许截断）
            c0 = sb[(sb["Length"] >= rule.CutLengthThreshold) & (sb["Length"] <= 798) & (~sb["CrystalBarNo"].isin(used)) & (sb["IsVirtualWarehouseBar"] != 1)]
            if len(c0) > 0:
                # 搭档池：所有未使用的晶棒（不限规格，_cut 内部会按规格匹配）
                partners = sb[~sb["CrystalBarNo"].isin(used)]
                # 调用 _cut，最小段长 60，使用人工截断逻辑
                r, u = self._cut(c0, partners, used, 60, rule)
                used.update(u)
                local_used.update(u)
                ap.extend(r)
                if r:
                    phase_log.append(f"P0强制截断:{len(r)}对")
        # P1a
        pa = sb[(sb["ContourStatus"]=="合格") & (sb["Length"]>=rule.AutoGlueMinLength)]
        r, u = self._greedy(pa, used, rule, True)
        used.update(u); local_used.update(u); ap.extend(r)
        if r: phase_log.append(f"P1a自动:{len(r)}对")

        # P1b
        pb = sb[(sb["Length"]>=rule.AutoGlueMinLength)]
        r, u = self._greedy(pb, used, rule)
        used.update(u); local_used.update(u); ap.extend(r)
        if r: phase_log.append(f"P1b人工:{len(r)}对")

        # ------------------ 截断阶段：增加库龄限制 ------------------
        # 定义待截断候选：库龄 > CutAndPairTimeoutHours（排除虚拟库棒，不允许截断/一开多）
        cut_candidates = sb[(sb["_age"] > rule.CutAndPairTimeoutHours) &
                            (~sb["CrystalBarNo"].isin(used)) &
                            (sb["IsVirtualWarehouseBar"] != 1)]

        # 定义短棒搭档：未使用
        short_partners = sb[(~sb["CrystalBarNo"].isin(used))]

        # P2 机器截断
        if len(cut_candidates) > 0 and len(short_partners) > 0:
            r, u = self._cut(cut_candidates, short_partners, used, rule.AutoGlueMinLength, rule)
            used.update(u); local_used.update(u); ap.extend(r)
            if r: phase_log.append(f"P2机截:{len(r)}对")

        # P3 人工截断（最小段长60）
        # 注意：此时cut_candidates可能已被P2消耗一部分，需重新从sb中获取剩余未用且满足库龄的长棒
        cut_candidates2 = sb[(sb["_age"] > rule.CutAndPairTimeoutHours) &
                            (~sb["CrystalBarNo"].isin(used)) &
                            (sb["IsVirtualWarehouseBar"] != 1)]
        short_partners2 = sb[(~sb["CrystalBarNo"].isin(used))]
        if len(cut_candidates2) > 0 and len(short_partners2) > 0:
            r, u = self._cut(cut_candidates2, short_partners2, used, 60, rule)
            used.update(u); local_used.update(u); ap.extend(r)
            if r: phase_log.append(f"P3人截:{len(r)}对")

        # P4 常规匹配（无截断）
        pr = sb[(sb["Length"]>=rule.AutoGlueMinLength) &
                (~sb["CrystalBarNo"].isin(used))]
        r, u = self._greedy(pr, used, rule)
        used.update(u); local_used.update(u); ap.extend(r)
        if r: phase_log.append(f"P4常规:{len(r)}对")

        # P5 双刀截断（最后手段）
        # 待截断长棒：库龄>CutAndPairTimeoutHours 且未使用（排除虚拟库棒）
        rl = sb[(sb["_age"] > rule.CutAndPairTimeoutHours) &
                (~sb["CrystalBarNo"].isin(used)) &
                (sb["IsVirtualWarehouseBar"] != 1)]
        # 搭档池：所有未使用的晶棒（不限长度）
        if len(rl) > 0:
            rs = sb[~sb["CrystalBarNo"].isin(used)]
            if len(rs) > 0:
                r, u = self._dcut(rl, rs, used, rule)
                used.update(u); local_used.update(u); ap.extend(r)
                if r: phase_log.append(f"P5双刀:{len(r)}对")

        return ap, local_used, phase_log

    # ==========================================
    # 【恢复】详细日志打印方法
    # ==========================================
    def run(self, req, client_ip="unknown", save_files=True, cutting_short_ids: Set[str] = None):
        """cutting_short_ids: 划线产出短棒的编码集合，用于直径匹配时区分划线棒和立库棒"""
        t0 = time.time()
        tid = uuid.uuid4().hex[:12]
        self._cutting_short_ids = cutting_short_ids or set()

        logger.info(f"[{tid}][请求] 来源={client_ip}, 规则数={len(req.FilterRules)}, 总库存={len(req.InventoryDataList)}")

        all_pairs_data = []
        all_unmatched_items = []
        global_used_ids: Set[str] = set()
        total_eligible_count = 0
        phase_summary = []
        rule_stats_list = []  # 存储每个规则的统计信息

        seen_ids = set()
        deduped_bars = []
        for bar in req.InventoryDataList:
            if bar.CrystalBarNo not in seen_ids:
                seen_ids.add(bar.CrystalBarNo)
                deduped_bars.append(bar)

        if len(deduped_bars) < len(req.InventoryDataList):
            logger.info(f"[{tid}][去重] {len(req.InventoryDataList)}→{len(deduped_bars)}")

        # 计算所有库存数据中StockInTime的最大值作为库龄计算基准时间
        stock_in_times = []
        for bar in deduped_bars:
            if bar.StockInTime and bar.StockInTime != "":
                try:
                    dt = pd.to_datetime(bar.StockInTime, errors="coerce")
                    if pd.notna(dt):
                        stock_in_times.append(dt)
                except (ValueError, TypeError, OverflowError):
                    pass

        if stock_in_times:
            base_time_for_age = max(stock_in_times)
            logger.info(f"[{tid}] 使用库存数据中最大时间 {base_time_for_age} 作为库龄计算基准")
        else:
            base_time_for_age = datetime.now()
            logger.warning(f"[{tid}] 未找到有效的StockInTime，使用当前时间作为库龄计算基准")

        for idx, rule in enumerate(req.FilterRules):
            logger.info(f"[{tid}][规则{idx}] 开始处理 -> Spec:{rule.Specification}, Range:[{rule.FinishedProductTolerance2}, {rule.FinishedProductTolerance}]")
            logger.info(f"[{tid}][DEBUG] 进入规则循环 {idx}")

            subset_df, reject_log = self._filter_subset(deduped_bars, rule, global_used_ids, tid, idx, base_time_for_age)

            if subset_df.empty:
                logger.warning(f"[{tid}][规则{idx}] 无可用库存，跳过。原因: {'; '.join(reject_log) if reject_log else '空'}")
                # 添加空的统计信息
                rule_stats_list.append({
                    'specification': rule.Specification or '',
                    'storage_location': rule.StorageLocation or '',
                    'pair_count': 0,
                    'unused_count': 0,
                    'cut_count': 0,
                    'avg_glue_length': 0,
                    'eligible_count': 0,
                    'manual_glue_count': 0,
                    'auto_glue_count': 0,
                    'avg_age': 0
                })
                continue

            total_eligible_count += len(subset_df)
            current_rule_used = set()
            rule_phase_log = []
            rule_pairs = []  # 存储当前规则的配对结果

            groups = subset_df.groupby(["Specification", "_lock_grp", "_trace_grp"], dropna=False)

            for (spec, lock_grp, trace_grp), sb in groups:
                sb = sb.copy()
                grp_label = f"{spec}/{lock_grp}/{trace_grp}"
                logger.debug(f"[{tid}][规则{idx}-{grp_label}] 开始匹配，数量:{len(sb)}")

                pairs, used_in_grp, logs = self._process_single_rule_logic(sb, rule, current_rule_used, tid, grp_label)

                current_rule_used.update(used_in_grp)
                if logs:
                    rule_phase_log.append(f"{grp_label}({', '.join(logs)})")

                for p in pairs:
                    a, b = p["a"], p["b"]
                    pair_item = PairItem(
                        TaskId=tid, CrystalBarNo1=a["CrystalBarNo"], CrystalBarNo2=b["CrystalBarNo"],
                        ProductCode=self._pick(a,b,"ProductCode"),
                        ProductName=self._pick(a,b,"ProductName"),
                        StorageLocation=self._pick(a,b,"StorageLocation"),
                        Specification=self._pick(a,b,"Specification"),
                        Model=self._pick(a,b,"Model"),
                        Grade=self._pick(a,b,"Grade"),
                        Length1=p["la"], Length2=p["lb"], TotalLength=p["total"],
                        StockInTime1=self._s(a.get("StockInTime")),
                        StockInTime2=self._s(b.get("StockInTime")),
                        IsOneCutMultipleBar1=p["ca"], IsOneCutMultipleBar2=p["cb"], IsLocked=0,
                        TraceOrderNo=self._pick(a,b,"TraceOrderNo"),
                        ExperimentOrderNo=self._pick(a,b,"ExperimentOrderNo"),
                        IsAutoGlue=p["auto"],
                        ADiameter1=a.get("ADiameter"), BDiameter1=a.get("BDiameter"),
                        ADiameter2=b.get("ADiameter"), BDiameter2=b.get("BDiameter"),
                        Iswarehouse1=1 if a.get("IsVirtualWarehouseBar", 0) == 1 else 0,
                        Iswarehouse2=1 if b.get("IsVirtualWarehouseBar", 0) == 1 else 0
                    )
                    all_pairs_data.append(pair_item)
                    rule_pairs.append(pair_item)  # 保存到当前规则的配对列表

            global_used_ids.update(current_rule_used)
            um_items = self._build_unmatched(subset_df, global_used_ids, rule, tid)
            all_unmatched_items.extend(um_items)

            if rule_phase_log:
                phase_summary.append(f"规则{idx}({rule.Specification}): {'; '.join(rule_phase_log)}")

            # 计算当前规则的统计信息
            pair_count = len(rule_pairs)
            unused_count = len(um_items)
            eligible_count = len(subset_df)

            # 计算开断刀数
            cut_count = sum(p.IsOneCutMultipleBar1 + p.IsOneCutMultipleBar2 for p in rule_pairs)

            # 计算平均粘棒长度（只计算非截断配对）
            glue_pairs = [p for p in rule_pairs if p.IsOneCutMultipleBar1 == 0 and p.IsOneCutMultipleBar2 == 0]
            avg_glue_length = 0
            if glue_pairs:
                total_length = sum(p.TotalLength for p in glue_pairs)
                avg_glue_length = total_length / len(glue_pairs)

            # 计算人工和自动粘棒数
            auto_glue_count = sum(1 for p in glue_pairs if p.IsAutoGlue == 1)
            manual_glue_count = len(glue_pairs) - auto_glue_count

            # 计算配棒平均库龄
            avg_age = 0
            if rule_pairs and base_time_for_age is not None:
                total_age = 0
                age_count = 0
                for p in rule_pairs:
                    # 计算棒1的库龄
                    if p.StockInTime1 and p.StockInTime1 != "":
                        try:
                            stock_time1 = pd.to_datetime(p.StockInTime1, errors="coerce")
                            if pd.notna(stock_time1):
                                total_age += (base_time_for_age - stock_time1).total_seconds() / 3600
                                age_count += 1
                        except:
                            pass

                    # 计算棒2的库龄
                    if p.StockInTime2 and p.StockInTime2 != "":
                        try:
                            stock_time2 = pd.to_datetime(p.StockInTime2, errors="coerce")
                            if pd.notna(stock_time2):
                                total_age += (base_time_for_age - stock_time2).total_seconds() / 3600
                                age_count += 1
                        except:
                            pass

                if age_count > 0:
                    avg_age = total_age / age_count

            rule_stats_list.append({
                'specification': rule.Specification or '',
                'storage_location': rule.StorageLocation or '',
                'pair_count': pair_count,
                'unused_count': unused_count,
                'cut_count': cut_count,
                'avg_glue_length': avg_glue_length,
                'eligible_count': eligible_count,
                'manual_glue_count': manual_glue_count,
                'auto_glue_count': auto_glue_count,
                'avg_age': avg_age
            })
            logger.info(f"[{tid}] 规则{idx}统计: 配对={pair_count}, 未使用={unused_count}, 可用={eligible_count}")

        ms = round((time.time()-t0)*1000)
        n_pairs = len(all_pairs_data)
        n_unmatched = len(all_unmatched_items)

        logger.info(f"[{tid}][阶段汇总] {' | '.join(phase_summary)}")
        msg = f"请求成功, 处理{len(req.FilterRules)}组规则, 总配对{n_pairs}组, 未匹配{n_unmatched}根, 耗时{ms}ms"
        return self._rsp(tid, all_pairs_data, all_unmatched_items, msg, True, 200)
    def _rsp(self, tid, items, unmatched, msg, ok, code):
        return MatchResponse(
            message=msg,
            data=ResponseData(Task=tid, pairs=items, unmatchedrod=unmatched),
            success=ok, timestamp=datetime.now(TZ8).isoformat(), code=code)

class CuttingEngine:

    @staticmethod
    def _floor1(v: float) -> float:
        """向下取整到0.1mm，避免round向上取整导致段和超过毛棒总长"""
        return math.floor(v * 10) / 10

    def __init__(self, config: SchedulingConfig = None):
        self.config = config or DEFAULT_CONFIG
        self.ec = self.config.equipment
        self.cc = self.config.cutting

    # ================================================================
    # 主入口
    # ================================================================

    def evaluate_raw_bar(
        self,
        raw_bar: RawBar,
        eligible_orders: List[ProductionOrder],
        remaining_demand: Dict[str, Dict[str, int]],
        inventory_shorts: List[dict],
        pairing_gate: Optional[Callable[[RawBarCuttingPlan, RawBar], bool]] = None,
    ) -> Optional[RawBarCuttingPlan]:
        """
        对单根毛棒评估所有划线方案，返回最优方案。
        remaining_demand: {OrderNo: {"whole": n, "pair": m}}
        inventory_shorts: 立库短棒的 dict 列表 (含 Specification, Length, ContourStatus)
        pairing_gate: 若提供，在排序前筛掉返回 False 的候选（典型为二期用一期 V4 配棒逻辑预判短棒可配性）。
        """
        L = raw_bar.TotalLength
        if L < self.cc.min_usable_short:
            return None

        candidates = []

        # 氧感知划线：若有 OxygenZones，优先用氧感知枚举
        if raw_bar.OxygenZones:
            oxy_plans = self._enumerate_oxygen_aware(raw_bar, eligible_orders, remaining_demand)
            candidates.extend(oxy_plans)

        # 一划: 逐个排产单尝试
        for order in eligible_orders:
            plans = self._enumerate_one_mark(L, order, remaining_demand)
            candidates.extend(plans)

        # 二划: C(n,2)组合
        if len(eligible_orders) >= 2:
            for o1, o2 in combinations(eligible_orders, 2):
                plans = self._enumerate_two_mark(L, o1, o2, remaining_demand)
                candidates.extend(plans)

        # 三划: C(n,3)组合
        if len(eligible_orders) >= 3:
            for o1, o2, o3 in combinations(eligible_orders, 3):
                plans = self._enumerate_three_mark(L, o1, o2, o3, remaining_demand)
                candidates.extend(plans)

        if not candidates:
            return None

        # 评分
        spec = raw_bar.Specification
        for plan in candidates:
            plan.RawBarCode = raw_bar.BarCode
            plan.Specification = spec
            plan.Score = self._score_plan(plan, remaining_demand, inventory_shorts, spec, eligible_orders, raw_bar)

        # 二期：可选 — 用一期配棒引擎筛掉短棒无法进入配对的方案（再按分排序）
        if pairing_gate is not None:
            n0 = len(candidates)
            gated = [p for p in candidates if pairing_gate(p, raw_bar)]
            if gated:
                candidates = gated
                if len(candidates) < n0:
                    logger.debug(
                        f"[划线] {raw_bar.BarCode} 一期配棒筛选: {n0}→{len(candidates)} 个候选"
                    )
            else:
                logger.warning(
                    f"[划线] {raw_bar.BarCode} 全部 {n0} 个候选均未通过一期配棒筛选，保留原候选"
                )

        candidates.sort(key=lambda p: p.Score, reverse=True)
        best = candidates[0]

        logger.debug(
            f"[划线] {raw_bar.BarCode}({L:.0f}mm, {spec}) 候选{len(candidates)}个, "
            f"最优: {best.PlanType} 整{best.WholeCount}短{best.ShortCount} "
            f"分={best.Score:.0f}"
        )
        return best

    # ================================================================
    # 一划方案枚举
    # ================================================================

    def _enumerate_one_mark(
        self, L: float, order: ProductionOrder,
        remaining: Dict[str, Dict[str, int]],
    ) -> List[RawBarCuttingPlan]:
        lo, hi = order.LengthMin, order.LengthMax
        kerf = self.cc.kerf_loss
        max_segs = self._get_max_segs(hi)
        plans = []

        demand_left = remaining.get(order.OrderNo, {}).get("whole", 0)
        n_max = min(max_segs, int(L / lo)) if lo > 0 else 0

        for n in range(min(n_max, demand_left + 2), 0, -1):
            result = self._try_uniform_cut(L, n, lo, hi, kerf)
            if result is None:
                continue
            seg_len, remainder = result

            # 处理剩余 → 短棒或废料
            segments, short_count, waste = self._handle_remainder(
                n, seg_len, remainder, kerf, order.OrderNo
            )
            if segments is None:
                continue

            equipment = self._determine_equipment(segments)
            if equipment == "infeasible":
                continue

            plans.append(RawBarCuttingPlan(
                TotalLength=L,
                PlanType="one_mark",
                OrderNosUsed=[order.OrderNo],
                Segments=segments,
                WholeCount=n,
                ShortCount=short_count,
                WasteLength=round(waste, 1),
                EquipmentType=equipment,
            ))
        return plans

    # ================================================================
    # 二划方案枚举
    # ================================================================

    def _enumerate_two_mark(
        self, L: float,
        o1: ProductionOrder, o2: ProductionOrder,
        remaining: Dict[str, Dict[str, int]],
    ) -> List[RawBarCuttingPlan]:
        kerf = self.cc.kerf_loss
        max_segs = self._get_max_segs(max(o1.LengthMax, o2.LengthMax))
        plans = []

        d1 = remaining.get(o1.OrderNo, {}).get("whole", 0)
        d2 = remaining.get(o2.OrderNo, {}).get("whole", 0)

        n1_max = min(max_segs - 1, int(L / o1.LengthMin) if o1.LengthMin > 0 else 0, d1 + 1)
        for n1 in range(1, n1_max + 1):
            n2_max = min(max_segs - n1, int(L / o2.LengthMin) if o2.LengthMin > 0 else 0, d2 + 1)
            for n2 in range(1, n2_max + 1):
                total_segs = n1 + n2
                total_kerfs = (total_segs - 1) * kerf
                usable = L - total_kerfs

                # 各取目标范围中值，检查可行性
                seg1, seg2 = self._allocate_two(
                    usable, n1, n2, o1.LengthMin, o1.LengthMax, o2.LengthMin, o2.LengthMax
                )
                if seg1 is None:
                    continue

                needed = n1 * seg1 + n2 * seg2
                remainder = usable - needed

                # 构建段列表（用取整后的值重新计算remainder）
                floored_seg1 = self._floor1(seg1)
                floored_seg2 = self._floor1(seg2)
                segments = []
                for i in range(n1):
                    segments.append(CuttingSegment(
                        SegIndex=len(segments) + 1,
                        SegLength=floored_seg1,
                        SegType="whole",
                        TargetOrderNo=o1.OrderNo,
                    ))
                for i in range(n2):
                    segments.append(CuttingSegment(
                        SegIndex=len(segments) + 1,
                        SegLength=floored_seg2,
                        SegType="whole",
                        TargetOrderNo=o2.OrderNo,
                    ))

                actual_remainder = remainder + n1 * (seg1 - floored_seg1) + n2 * (seg2 - floored_seg2)
                short_count = 0
                waste = max(0, actual_remainder)
                if actual_remainder >= self.cc.min_usable_short + kerf:
                    short_len = actual_remainder - kerf
                    short_len = self._avoid_dangerous_length(short_len)
                    if short_len >= self.cc.min_usable_short:
                        segments.append(CuttingSegment(
                            SegIndex=len(segments) + 1,
                            SegLength=self._floor1(short_len),
                            SegType="short",
                        ))
                        short_count = 1
                        waste = 0

                if short_count > self.cc.max_short_segments:
                    continue

                equipment = self._determine_equipment(segments)
                if equipment == "infeasible":
                    continue

                plans.append(RawBarCuttingPlan(
                    TotalLength=L,
                    PlanType="two_mark",
                    OrderNosUsed=[o1.OrderNo, o2.OrderNo],
                    Segments=segments,
                    WholeCount=n1 + n2,
                    ShortCount=short_count,
                    WasteLength=round(waste, 1),
                    EquipmentType=equipment,
                ))
        return plans

    # ================================================================
    # 三划方案枚举
    # ================================================================

    def _enumerate_three_mark(
        self, L: float,
        o1: ProductionOrder, o2: ProductionOrder, o3: ProductionOrder,
        remaining: Dict[str, Dict[str, int]],
    ) -> List[RawBarCuttingPlan]:
        kerf = self.cc.kerf_loss
        max_segs = self._get_max_segs(max(o1.LengthMax, o2.LengthMax, o3.LengthMax))
        plans = []

        d1 = remaining.get(o1.OrderNo, {}).get("whole", 0)
        d2 = remaining.get(o2.OrderNo, {}).get("whole", 0)
        d3 = remaining.get(o3.OrderNo, {}).get("whole", 0)

        # 早期剪枝：如果毛棒长度不够三段最小长度，直接返回
        min_total = o1.LengthMin + o2.LengthMin + o3.LengthMin + 2 * kerf
        if L < min_total:
            return plans

        n1_max = min(max_segs - 2, d1 + 1, int(L / o1.LengthMin) if o1.LengthMin > 0 else 0)
        for n1 in range(1, n1_max + 1):
            # 剪枝：n1段已用长度 + n2、n3最少各1段最小长度 > L 则停止
            used_by_n1 = n1 * o1.LengthMin
            if used_by_n1 + o2.LengthMin + o3.LengthMin + (n1 + 1) * kerf > L:
                break

            n2_max = min(max_segs - n1 - 1, d2 + 1)
            for n2 in range(1, n2_max + 1):
                used_by_n12 = used_by_n1 + n2 * o2.LengthMin
                if used_by_n12 + o3.LengthMin + (n1 + n2) * kerf > L:
                    break

                n3_max = min(max_segs - n1 - n2, d3 + 1)
                for n3 in range(1, n3_max + 1):
                    total_segs = n1 + n2 + n3
                    total_kerfs = (total_segs - 1) * kerf
                    usable = L - total_kerfs
                    # 剪枝：总最小需求 > 可用长度则本层break
                    if used_by_n12 + n3 * o3.LengthMin > usable:
                        break

                    seg1, seg2, seg3 = self._allocate_three(
                        usable, n1, n2, n3,
                        o1.LengthMin, o1.LengthMax,
                        o2.LengthMin, o2.LengthMax,
                        o3.LengthMin, o3.LengthMax,
                    )
                    if seg1 is None:
                        continue

                    needed = n1 * seg1 + n2 * seg2 + n3 * seg3
                    remainder = usable - needed

                    # 用取整后的值重新计算remainder
                    floored_seg1 = self._floor1(seg1)
                    floored_seg2 = self._floor1(seg2)
                    floored_seg3 = self._floor1(seg3)
                    segments = []
                    for _ in range(n1):
                        segments.append(CuttingSegment(
                            SegIndex=len(segments) + 1,
                            SegLength=floored_seg1,
                            SegType="whole",
                            TargetOrderNo=o1.OrderNo,
                        ))
                    for _ in range(n2):
                        segments.append(CuttingSegment(
                            SegIndex=len(segments) + 1,
                            SegLength=floored_seg2,
                            SegType="whole",
                            TargetOrderNo=o2.OrderNo,
                        ))
                    for _ in range(n3):
                        segments.append(CuttingSegment(
                            SegIndex=len(segments) + 1,
                            SegLength=floored_seg3,
                            SegType="whole",
                            TargetOrderNo=o3.OrderNo,
                        ))

                    actual_remainder = remainder + n1 * (seg1 - floored_seg1) + n2 * (seg2 - floored_seg2) + n3 * (seg3 - floored_seg3)
                    short_count = 0
                    waste = max(0, actual_remainder)
                    if actual_remainder >= self.cc.min_usable_short + kerf:
                        short_len = actual_remainder - kerf
                        short_len = self._avoid_dangerous_length(short_len)
                        if short_len >= self.cc.min_usable_short:
                            segments.append(CuttingSegment(
                                SegIndex=len(segments) + 1,
                                SegLength=self._floor1(short_len),
                                SegType="short",
                            ))
                            short_count = 1
                            waste = 0

                    if short_count > self.cc.max_short_segments:
                        continue

                    equipment = self._determine_equipment(segments)
                    if equipment == "infeasible":
                        continue

                    plans.append(RawBarCuttingPlan(
                        TotalLength=L,
                        PlanType="three_mark",
                        OrderNosUsed=[o1.OrderNo, o2.OrderNo, o3.OrderNo],
                        Segments=segments,
                        WholeCount=n1 + n2 + n3,
                        ShortCount=short_count,
                        WasteLength=round(waste, 1),
                        EquipmentType=equipment,
                    ))
        return plans

    # ================================================================
    # 评分
    # ================================================================

    def _score_plan(
        self,
        plan: RawBarCuttingPlan,
        remaining: Dict[str, Dict[str, int]],
        inventory_shorts: List[dict],
        spec: str,
        eligible_orders: List[ProductionOrder] = None,
        raw_bar: RawBar = None,
    ) -> float:
        """
        评分权重:
          +1000 × 整棒数         (最大化整棒)
          + 500 × 有效满足数      (不超需求部分的整棒)
          - 200 × 短棒数          (最小化短棒)
          + 100 × 短棒配对可行性  (库存中有搭档)
          -  50 × 避开断区域短棒  (600-790mm的短棒不利)
          -   1 × 废料长度
          - 900 × 落在高氧区的整棒数 (氧感知惩罚)
        """
        w = self.cc  # 评分权重来自配置
        score = w.score_whole_bar * plan.WholeCount

        # 有效满足: 不超过剩余需求的整棒才有效
        order_segs: Dict[str, int] = {}
        for seg in plan.Segments:
            if seg.SegType == "whole" and seg.TargetOrderNo:
                order_segs[seg.TargetOrderNo] = order_segs.get(seg.TargetOrderNo, 0) + 1
        for ono, cnt in order_segs.items():
            demand = remaining.get(ono, {}).get("whole", 0)
            effective = min(cnt, max(demand, 0))
            score += w.score_effective_fill * effective

        score -= w.score_short_penalty * plan.ShortCount

        # 短棒配对可行性
        pair_lo, pair_hi = 600, 950
        if eligible_orders:
            pair_lo = min(o.LengthMin for o in eligible_orders)
            pair_hi = max(o.LengthMax for o in eligible_orders)
        for seg in plan.Segments:
            if seg.SegType == "short" and seg.SegLength >= self.cc.min_usable_short:
                pairable = self._check_pairable(seg.SegLength, spec, inventory_shorts, pair_lo, pair_hi)
                score += w.score_pairable_bonus * pairable
                if self.cc.avoid_cut_length_min <= seg.SegLength <= self.cc.avoid_cut_length_max:
                    score -= w.score_avoid_cut_penalty

        score -= 1.0 * plan.WasteLength

        # 氧感知惩罚：整棒段落在高氧区时重罚
        if raw_bar and raw_bar.OxygenZones and plan.PlanType != "oxygen_aware":
            bad_zones = [z for z in raw_bar.OxygenZones if z["type"] != "good"]
            if bad_zones:
                kerf = self.cc.kerf_loss
                pos = 0.0
                for seg in plan.Segments:
                    seg_start = pos
                    seg_end = pos + seg.SegLength
                    if seg.SegType == "whole":
                        for bz in bad_zones:
                            overlap = min(seg_end, bz["end"]) - max(seg_start, bz["start"])
                            if overlap > 0:
                                overlap_ratio = overlap / seg.SegLength
                                score -= 900 * overlap_ratio
                    pos = seg_end + kerf
        return score

    def _check_pairable(
        self, short_len: float, spec: str, inventory_shorts: List[dict],
        pair_lo: float = 600, pair_hi: float = 950,
    ) -> float:
        """检查短棒在库存中能否找到配对搭档"""
        for inv in inventory_shorts:
            if (inv.get("Specification") or "").strip() != spec:
                continue
            if inv.get("ContourStatus") != "合格":
                continue
            total = short_len + (inv.get("Length") or 0)
            if pair_lo <= total <= pair_hi:
                return 1.0
        return 0.0

    # ================================================================
    # 辅助方法
    # ================================================================

    def _get_max_segs(self, max_seg_len: float) -> int:
        if max_seg_len <= self.ec.multi_station_seg_max:
            return self.ec.multi_station_max_segs
        elif max_seg_len <= self.ec.single_station_seg_max:
            return self.ec.single_station_max_segs
        return 0

    def _determine_equipment(self, segments: List[CuttingSegment]) -> str:
        if not segments:
            return "infeasible"
        # 只检查整棒段的长度约束，短棒段不受设备最小段长限制
        whole_segs = [s for s in segments if s.SegType == "whole"]
        max_len = max(s.SegLength for s in segments)
        min_whole_len = min(s.SegLength for s in whole_segs) if whole_segs else 0
        n = len(segments)
        if (max_len <= self.ec.multi_station_seg_max
                and min_whole_len >= self.ec.multi_station_seg_min
                and n <= self.ec.multi_station_max_segs):
            return "multi_station"
        elif max_len <= self.ec.single_station_seg_max:
            return "single_station"
        return "infeasible"

    def _try_uniform_cut(
        self, L: float, n: int, lo: float, hi: float, kerf: float
    ):
        """尝试均匀切割n段，返回(段长, 剩余)或None"""
        total_kerfs = (n - 1) * kerf
        if n * lo + total_kerfs > L:
            return None
        usable = L - total_kerfs

        # 优先取上限
        if n * hi <= usable:
            seg_len = hi
        else:
            seg_len = usable / n
            if seg_len < lo:
                return None

        seg_len = min(seg_len, hi)
        remainder = usable - n * seg_len
        return seg_len, remainder

    def _handle_remainder(
        self, n_whole: int, seg_len: float, remainder: float,
        kerf: float, order_no: str,
    ):
        """处理切割后的剩余部分 → 段列表"""
        floored_seg = self._floor1(seg_len)
        segments = []
        for i in range(n_whole):
            segments.append(CuttingSegment(
                SegIndex=i + 1,
                SegLength=floored_seg,
                SegType="whole",
                TargetOrderNo=order_no,
            ))

        # 用取整后的段长重新计算剩余，避免累积误差导致段长总和超过毛棒长度
        actual_remainder = remainder + n_whole * (seg_len - floored_seg)

        short_count = 0
        waste = max(0, actual_remainder)

        if actual_remainder >= self.cc.min_usable_short + kerf:
            short_len = actual_remainder - kerf
            short_len = self._avoid_dangerous_length(short_len)
            if short_len >= self.cc.min_usable_short:
                segments.append(CuttingSegment(
                    SegIndex=n_whole + 1,
                    SegLength=self._floor1(short_len),
                    SegType="short",
                ))
                short_count = 1
                waste = 0

        if short_count > self.cc.max_short_segments:
            return None, 0, 0
        return segments, short_count, waste

    def _avoid_dangerous_length(self, short_len: float) -> float:
        """
        避开断区域 [600, 790]mm 的短棒应尽量避免。
        如果短棒恰好落在此区域，不强制调整（由评分负权重处理），
        保持实际长度不变。
        """
        return short_len

    def _allocate_two(
        self, usable: float,
        n1: int, n2: int,
        lo1: float, hi1: float, lo2: float, hi2: float,
    ):
        """为二划方案分配每段长度"""
        min_needed = n1 * lo1 + n2 * lo2
        if min_needed > usable:
            return None, None

        # 各取上限
        max_needed = n1 * hi1 + n2 * hi2
        if max_needed <= usable:
            return hi1, hi2

        # 各取中值
        mid1 = (lo1 + hi1) / 2
        mid2 = (lo2 + hi2) / 2
        needed = n1 * mid1 + n2 * mid2
        if needed <= usable:
            # 尝试把多余分配给各段(优先分给段1)
            extra = usable - needed
            add1 = min(hi1 - mid1, extra / n1) if n1 > 0 else 0
            seg1 = mid1 + add1
            extra -= add1 * n1
            add2 = min(hi2 - mid2, extra / n2) if n2 > 0 else 0
            seg2 = mid2 + add2
            return seg1, seg2

        # 取下限检查
        lo_needed = n1 * lo1 + n2 * lo2
        if lo_needed > usable:
            return None, None

        # 按比例分配
        ratio = (usable - lo_needed) / (max_needed - lo_needed) if max_needed > lo_needed else 0
        seg1 = lo1 + ratio * (hi1 - lo1)
        seg2 = lo2 + ratio * (hi2 - lo2)
        return seg1, seg2

    def _allocate_three(
        self, usable: float,
        n1: int, n2: int, n3: int,
        lo1: float, hi1: float,
        lo2: float, hi2: float,
        lo3: float, hi3: float,
    ):
        """为三划方案分配每段长度"""
        min_needed = n1 * lo1 + n2 * lo2 + n3 * lo3
        if min_needed > usable:
            return None, None, None

        max_needed = n1 * hi1 + n2 * hi2 + n3 * hi3
        if max_needed <= usable:
            return hi1, hi2, hi3

        # 中值优化：先取中值，再分配多余
        mid1 = (lo1 + hi1) / 2
        mid2 = (lo2 + hi2) / 2
        mid3 = (lo3 + hi3) / 2
        mid_needed = n1 * mid1 + n2 * mid2 + n3 * mid3
        if mid_needed <= usable:
            extra = usable - mid_needed
            add1 = min(hi1 - mid1, extra / n1) if n1 > 0 else 0
            seg1 = mid1 + add1
            extra -= add1 * n1
            add2 = min(hi2 - mid2, extra / n2) if n2 > 0 else 0
            seg2 = mid2 + add2
            extra -= add2 * n2
            add3 = min(hi3 - mid3, extra / n3) if n3 > 0 else 0
            seg3 = mid3 + add3
            return seg1, seg2, seg3

        lo_needed = min_needed
        ratio = (usable - lo_needed) / (max_needed - lo_needed) if max_needed > lo_needed else 0
        seg1 = lo1 + ratio * (hi1 - lo1)
        seg2 = lo2 + ratio * (hi2 - lo2)
        seg3 = lo3 + ratio * (hi3 - lo3)
        return seg1, seg2, seg3

    # ================================================================
    # 氧感知划线
    # ================================================================

    def _enumerate_oxygen_aware(
        self, raw_bar: RawBar,
        eligible_orders: List[ProductionOrder],
        remaining: Dict[str, Dict[str, int]],
    ) -> List[RawBarCuttingPlan]:
        """氧感知划线：在好料段切整棒，在高氧段内选切点拼接余料。"""
        zones = raw_bar.OxygenZones
        if not zones:
            return []

        L = raw_bar.TotalLength
        kerf = self.cc.kerf_loss
        plans = []

        good_zones = [z for z in zones if z["type"] == "good"]
        bad_zones = [z for z in zones if z["type"] != "good"]

        if not good_zones:
            return []

        for order in eligible_orders:
            lo, hi = order.LengthMin, order.LengthMax
            demand_left = remaining.get(order.OrderNo, {}).get("whole", 0)
            if demand_left <= 0:
                continue

            all_segments = []
            total_whole = 0
            total_short = 0
            total_waste = 0.0
            good_remainders = []  # 每个好料段切完整棒后的余料（不立即转短棒）

            # 第一轮：每个好料段切整棒，记录余料
            for gz in good_zones:
                seg_len = gz["end"] - gz["start"]
                if seg_len < lo:
                    good_remainders.append(seg_len)
                    continue

                max_segs = self._get_max_segs(hi)
                n_max = min(max_segs, int(seg_len / lo)) if lo > 0 else 0
                n = min(n_max, demand_left - total_whole + 1)

                best_n, best_seg_len, best_remainder = 0, 0, seg_len
                for try_n in range(n, 0, -1):
                    total_kerfs = (try_n - 1) * kerf
                    usable = seg_len - total_kerfs
                    if try_n * lo > usable:
                        continue
                    s = min(hi, usable / try_n)
                    if s < lo:
                        continue
                    best_n = try_n
                    best_seg_len = s
                    best_remainder = usable - try_n * s
                    break

                floored = self._floor1(best_seg_len)
                actual_remainder = best_remainder + best_n * (best_seg_len - floored)

                for _ in range(best_n):
                    all_segments.append(CuttingSegment(
                        SegIndex=len(all_segments) + 1,
                        SegLength=floored,
                        SegType="whole",
                        TargetOrderNo=order.OrderNo,
                    ))
                total_whole += best_n
                good_remainders.append(actual_remainder)

            # 第二轮：跨高氧段借料凑整棒
            salvage_whole = 0
            salvage_waste = 0.0
            for bz in bad_zones:
                left_idx = None
                right_idx = None
                for gi, gz in enumerate(good_zones):
                    if gz["end"] <= bz["start"] + 1:
                        left_idx = gi
                    if gz["start"] >= bz["end"] - 1 and right_idx is None:
                        right_idx = gi
                if left_idx is None or right_idx is None:
                    continue
                if left_idx >= len(good_remainders) or right_idx >= len(good_remainders):
                    continue
                left_rem = good_remainders[left_idx]
                right_rem = good_remainders[right_idx]

                # 方案A：左余料+右余料直接凑（丢掉整个高氧段）
                combo = left_rem + right_rem - kerf
                if lo <= combo <= hi:
                    all_segments.append(CuttingSegment(
                        SegIndex=len(all_segments) + 1,
                        SegLength=self._floor1(combo),
                        SegType="whole",
                        TargetOrderNo=order.OrderNo,
                    ))
                    salvage_whole += 1
                    total_whole += 1
                    good_remainders[left_idx] = 0
                    good_remainders[right_idx] = 0
                    continue

                # 方案B：左余料向高氧段内延伸凑整棒
                bad_len = bz["end"] - bz["start"]
                if left_rem >= self.cc.min_usable_short:
                    extend_needed = hi - left_rem
                    if kerf < extend_needed < bad_len:
                        all_segments.append(CuttingSegment(
                            SegIndex=len(all_segments) + 1,
                            SegLength=self._floor1(hi),
                            SegType="whole",
                            TargetOrderNo=order.OrderNo,
                        ))
                        salvage_whole += 1
                        total_whole += 1
                        salvage_waste += bad_len - extend_needed
                        good_remainders[left_idx] = 0
                        continue

                # 方案C：右余料向高氧段内延伸凑整棒
                if right_rem >= self.cc.min_usable_short:
                    extend_needed = hi - right_rem
                    if kerf < extend_needed < bad_len:
                        all_segments.append(CuttingSegment(
                            SegIndex=len(all_segments) + 1,
                            SegLength=self._floor1(hi),
                            SegType="whole",
                            TargetOrderNo=order.OrderNo,
                        ))
                        salvage_whole += 1
                        total_whole += 1
                        salvage_waste += bad_len - extend_needed
                        good_remainders[right_idx] = 0
                        continue

            # 第三轮：剩余余料转短棒
            for rem in good_remainders:
                if rem >= self.cc.min_usable_short + kerf:
                    short_len = rem - kerf
                    if short_len >= self.cc.min_usable_short:
                        all_segments.append(CuttingSegment(
                            SegIndex=len(all_segments) + 1,
                            SegLength=self._floor1(short_len),
                            SegType="short",
                        ))
                        total_short += 1

            if total_whole == 0:
                continue

            equipment = self._determine_equipment(all_segments)
            if equipment == "infeasible":
                continue

            waste_from_bad = sum(bz["end"] - bz["start"] for bz in bad_zones) - salvage_waste
            total_waste += max(0, waste_from_bad)

            plan = RawBarCuttingPlan(
                TotalLength=L,
                PlanType="oxygen_aware",
                OrderNosUsed=[order.OrderNo],
                Segments=all_segments,
                WholeCount=total_whole,
                ShortCount=total_short,
                WasteLength=round(total_waste, 1),
                EquipmentType=equipment,
            )
            plan.Score = 800 * 0  # 基础分，后续由 _score_plan 覆盖
            plans.append(plan)

        return plans

@dataclass
class PhaseResult:
    """单阶段处理结果"""
    plans: List[RawBarCuttingPlan] = field(default_factory=list)
    produced_shorts: List[InventoryBar] = field(default_factory=list)
    pairs: List[PairItem] = field(default_factory=list)
    unmatched: List[UnmatchedRodItem] = field(default_factory=list)
    remaining_raws: List[RawBar] = field(default_factory=list)
    remaining_inv: List[InventoryBar] = field(default_factory=list)


def _short_bar_id(raw_code: str, segment_index: int, task_id: str) -> str:
    return f"{raw_code}_S{segment_index}_{task_id[:6]}"


class SchedulingEngine:

    def __init__(self, config: SchedulingConfig = None):
        self.config = config or DEFAULT_CONFIG
        self.cutter = CuttingEngine(self.config)
        self._raw_diameter_map: Dict[str, tuple] = {}
        self.unmatched_by_order = defaultdict(list)
        self.orders_by_paired_bar: Dict[str, Set[str]] = defaultdict(set)
        self.pairer = V4Engine()

    # ================================================================
    # 主入口
    # ================================================================

    def run(self, req: SchedulingRequest) -> SchedulingResponse:
        tid = uuid.uuid4().hex[:12]
        ts = datetime.now(TZ8).isoformat()

        logger.info(
            f"[{tid}][排产] 开始: 排产单{len(req.Orders)}个, "
            f"毛棒{len(req.RawBars)}根, 库存{len(req.InventoryBars)}根"
        )

        try:
            # 0. 校验
            self._validate_orders(req.Orders)

            # 1. 需求追踪表
            remaining: Dict[str, Dict[str, int]] = {}
            for o in req.Orders:
                remaining[o.OrderNo] = {
                    "whole": o.WholeBarCount,
                    "pair": o.PairBarCount,
                }

            # 2. 分离强制/非强制
            forced = [o for o in req.Orders if o.ForcePriority]
            normal = [o for o in req.Orders if not o.ForcePriority]

            # 3. 资源池
            avail_raws = list(req.RawBars)
            avail_inv = list(req.InventoryBars)
            all_plans: List[RawBarCuttingPlan] = []
            all_pairs: List[PairItem] = []
            all_unmatched: List[UnmatchedRodItem] = []
            all_produced_shorts: List[InventoryBar] = []

            # Phase 1: 强制单
            for fo in forced:
                logger.info(f"[{tid}][Phase1] 处理强制单: {fo.OrderNo} ({fo.Specification} {fo.LengthMin}-{fo.LengthMax})")
                result = self._process_forced(fo, avail_raws, avail_inv, remaining, tid)
                all_plans.extend(result.plans)
                all_produced_shorts.extend(result.produced_shorts)
                all_pairs.extend(result.pairs)
                all_unmatched.extend(result.unmatched)
                avail_raws = result.remaining_raws
                avail_inv = result.remaining_inv

            # Phase 2: 非强制单(全局寻优)
            if normal:
                logger.info(f"[{tid}][Phase2] 处理非强制单: {len(normal)}个")
                result = self._process_normal(normal, avail_raws, avail_inv, remaining, tid)
                all_plans.extend(result.plans)
                all_produced_shorts.extend(result.produced_shorts)
                all_pairs.extend(result.pairs)
                all_unmatched.extend(result.unmatched)

            # 4. 汇总
            fulfillments = self._calc_fulfillments(req.Orders, remaining)
            total_whole = sum(p.WholeCount for p in all_plans)
            total_short = sum(p.ShortCount for p in all_plans)
            total_pairs = len(all_pairs)

            overall_rate = 0.0
            if fulfillments:
                # 零需求订单不计入平均达成率
                active_fulfillments = [f for f in fulfillments if f.OverallFulfillmentRate > 0 or (f.WholeBarDemand + f.PairBarDemand) > 0]
                if active_fulfillments:
                    overall_rate = sum(f.OverallFulfillmentRate for f in active_fulfillments) / len(active_fulfillments)

            result_data = SchedulingResult(
                TaskId=tid,
                Timestamp=ts,
                CuttingPlans=all_plans,
                pairs=all_pairs,
                unmatchedrod=all_unmatched,
                Fulfillments=fulfillments,
                TotalRawBarsUsed=len(all_plans),
                TotalRawBarsAvailable=len(req.RawBars),
                TotalWholeProduced=total_whole,
                TotalShortsProduced=total_short,
                TotalPairsFormed=total_pairs,
                OverallFulfillmentRate=round(overall_rate, 4),
            )

            msg = (
                f"排产完成: 使用毛棒{len(all_plans)}/{len(req.RawBars)}根, "
                f"产出整棒{total_whole}根, 短棒{total_short}根, "
                f"配对{total_pairs}组, 综合达成率{overall_rate:.1%}"
            )
            logger.info(f"[{tid}][排产] {msg}")

            return SchedulingResponse(
                message=msg, data=result_data,
                success=True, timestamp=ts, code=200,
            )

        except Exception as e:
            import traceback
            logger.error(f"[{tid}][排产异常] {e}\n{traceback.format_exc()}")
            return SchedulingResponse(
                message=f"排产失败: {str(e)}",
                data=SchedulingResult(TaskId=tid, Timestamp=ts),
                success=False, timestamp=ts, code=500,
            )

    # ================================================================
    # Phase 1: 强制单处理
    # ================================================================

    def _process_forced(
        self,
        order: ProductionOrder,
        avail_raws: List[RawBar],
        avail_inv: List[InventoryBar],
        remaining: Dict[str, Dict[str, int]],
        tid: str,
    ) -> PhaseResult:
        # 筛选可用毛棒(规格+锁定原因匹配)
        eligible = self._match_raws_to_order(avail_raws, order)
        eligible.sort(key=lambda r: r.TotalLength, reverse=True)

        used_raw_codes: Set[str] = set()
        plans: List[RawBarCuttingPlan] = []
        produced_shorts: List[InventoryBar] = []

        # 构造库存短棒的dict列表(用于评分)
        inv_dicts = self._inv_to_dicts(avail_inv, order.Specification)

        for raw in eligible:
            if remaining[order.OrderNo]["whole"] <= 0:
                break

            plan = self.cutter.evaluate_raw_bar(
                raw, [order], remaining, inv_dicts,
                pairing_gate=lambda pl, r, o=order, inv=avail_inv, t=tid: self._plan_passes_v4_pair_gate(
                    pl, r, t, inv, [o], remaining, o.Specification, [o],
                ),
            )
            if not plan:
                continue

            plans.append(plan)
            used_raw_codes.add(raw.BarCode)

            # 更新需求 + 收集短棒
            for seg in plan.Segments:
                if seg.SegType == "whole" and seg.TargetOrderNo == order.OrderNo:
                    remaining[order.OrderNo]["whole"] = max(
                        0, remaining[order.OrderNo]["whole"] - 1
                    )
                elif seg.SegType == "short":
                    produced_shorts.append(self._seg_to_inventory_bar(raw, seg, tid))
                    self._register_short_diameter(raw, seg, tid)

        remaining_raws = [r for r in avail_raws if r.BarCode not in used_raw_codes]

        # 配棒: 产出短棒 + 立库短棒 → V4Engine
        pairs, unmatched, remaining_inv = self._run_pairing(
            order, produced_shorts, avail_inv, remaining, tid
        )

        logger.info(
            f"[{tid}][Phase1] {order.OrderNo}: 用毛棒{len(plans)}根, "
            f"整棒{sum(p.WholeCount for p in plans)}, "
            f"短棒{len(produced_shorts)}, 配对{len(pairs)}组, "
            f"剩余需求: 整{remaining[order.OrderNo]['whole']} 配{remaining[order.OrderNo]['pair']}"
        )

        return PhaseResult(
            plans=plans,
            produced_shorts=produced_shorts,
            pairs=pairs,
            unmatched=unmatched,
            remaining_raws=remaining_raws,
            remaining_inv=remaining_inv,
        )

    # ================================================================
    # Phase 2: 非强制单全局寻优
    # ================================================================

    def _process_normal(
        self,
        orders: List[ProductionOrder],
        avail_raws: List[RawBar],
        avail_inv: List[InventoryBar],
        remaining: Dict[str, Dict[str, int]],
        tid: str,
    ) -> PhaseResult:
        plans: List[RawBarCuttingPlan] = []
        produced_shorts: List[InventoryBar] = []
        used_raw_codes: Set[str] = set()

        # 按规格分组
        raws_by_spec: Dict[str, List[RawBar]] = defaultdict(list)
        for r in avail_raws:
            raws_by_spec[r.Specification].append(r)

        orders_by_spec: Dict[str, List[ProductionOrder]] = defaultdict(list)
        for o in orders:
            orders_by_spec[o.Specification].append(o)

        inv_dicts_by_spec: Dict[str, List[dict]] = defaultdict(list)
        for b in avail_inv:
            spec = (b.Specification or "").strip()
            if spec:
                inv_dicts_by_spec[spec].append(self._inv_bar_to_dict(b))

        for spec, spec_raws in raws_by_spec.items():
            spec_orders = orders_by_spec.get(spec, [])
            if not spec_orders:
                continue

            # 过滤掉需求已满的排产单
            active_orders = [
                o for o in spec_orders
                if remaining.get(o.OrderNo, {}).get("whole", 0) > 0
            ]
            if not active_orders:
                continue

            spec_raws.sort(key=lambda r: r.TotalLength, reverse=True)
            inv_dicts = inv_dicts_by_spec.get(spec, [])

            for raw in spec_raws:
                # 重新过滤活跃订单
                active_orders = [
                    o for o in spec_orders
                    if remaining.get(o.OrderNo, {}).get("whole", 0) > 0
                ]
                if not active_orders:
                    break

                # 筛选与毛棒锁定原因匹配的排产单
                eligible_orders = self._match_orders_to_raw(active_orders, raw)
                if not eligible_orders:
                    continue

                plan = self.cutter.evaluate_raw_bar(
                    raw, eligible_orders, remaining, inv_dicts,
                    pairing_gate=lambda pl, r, el=eligible_orders, inv=avail_inv, t=tid, sp=spec, so=spec_orders: self._plan_passes_v4_pair_gate(
                        pl, r, t, inv, el, remaining, sp, so,
                    ),
                )
                if not plan:
                    continue

                plans.append(plan)
                used_raw_codes.add(raw.BarCode)

                for seg in plan.Segments:
                    if seg.SegType == "whole" and seg.TargetOrderNo:
                        ono = seg.TargetOrderNo
                        remaining[ono]["whole"] = max(0, remaining[ono]["whole"] - 1)
                    elif seg.SegType == "short":
                        produced_shorts.append(self._seg_to_inventory_bar(raw, seg, tid))
                        self._register_short_diameter(raw, seg, tid)

        # 统一配棒: 按规格分组做配棒
        all_pairs: List[PairItem] = []
        all_unmatched: List[UnmatchedRodItem] = []

        # 收集所有需要配棒的排产单
        pair_orders = [
            o for o in orders
            if remaining.get(o.OrderNo, {}).get("pair", 0) > 0
        ]
        for order in pair_orders:
            pairs, unmatched, avail_inv = self._run_pairing(
                order, produced_shorts, avail_inv, remaining, tid
            )
            all_pairs.extend(pairs)
            all_unmatched.extend(unmatched)
            # 移除已配对的短棒，防止同一根短棒被分配给多个订单
            used_in_pairs: Set[str] = set()
            for p in pairs:
                used_in_pairs.add(p.CrystalBarNo1)
                used_in_pairs.add(p.CrystalBarNo2)
            produced_shorts = [s for s in produced_shorts if s.CrystalBarNo not in used_in_pairs]

        logger.info(
            f"[{tid}][Phase2] 使用毛棒{len(plans)}根, "
            f"整棒{sum(p.WholeCount for p in plans)}, "
            f"短棒{len(produced_shorts)}, 配对{len(all_pairs)}组"
        )

        return PhaseResult(
            plans=plans,
            produced_shorts=produced_shorts,
            pairs=all_pairs,
            unmatched=all_unmatched,
            remaining_raws=[r for r in avail_raws if r.BarCode not in used_raw_codes],
            remaining_inv=avail_inv,
        )

    # ================================================================
    # 划线候选筛选：一期 V4 配棒门控（与 _run_pairing 同池、同 FilterRule）
    # ================================================================

    def _spec_has_pair_demand(
        self, orders: List[ProductionOrder], remaining: Dict, spec: str
    ) -> bool:
        sp = (spec or "").strip()
        for o in orders:
            if (o.Specification or "").strip() != sp:
                continue
            if remaining.get(o.OrderNo, {}).get("pair", 0) > 0:
                return True
        return False

    def _pick_order_for_v4_gate(
        self, eligible_orders: List[ProductionOrder], remaining: Dict
    ) -> Optional[ProductionOrder]:
        for o in eligible_orders:
            if remaining.get(o.OrderNo, {}).get("pair", 0) > 0:
                return o
        return eligible_orders[0] if eligible_orders else None

    def _v4_short_can_pair(
        self,
        raw: RawBar,
        seg: CuttingSegment,
        tid: str,
        warehouse: List[InventoryBar],
        ref_order: ProductionOrder,
    ) -> bool:
        """将单段短棒与立库同锁池合并后跑一期 V4，判断是否出现在配对结果中。"""
        short_bar = self._seg_to_inventory_bar(raw, seg, tid)
        pool: List[InventoryBar] = []
        o_lock = self._norm_lock(ref_order.LockReason)
        spec = (raw.Specification or "").strip()
        for bar in warehouse:
            if (bar.Specification or "").strip() != spec:
                continue
            bar_lock = self._norm_lock(bar.IsLockedReason)
            if o_lock:
                if bar_lock == o_lock:
                    pool.append(bar)
            else:
                if not bar_lock:
                    pool.append(bar)
        pool.append(short_bar)
        if len(pool) < 2:
            return False
        rule = FilterRule(
            Specification=ref_order.Specification,
            FinishedProductTolerance=ref_order.LengthMax,
            FinishedProductTolerance2=ref_order.LengthMin,
            DiameterDifference=self.config.cutting.diameter_diff_max,
            AutoGlueMinLength=self.config.cutting.auto_glue_min_length,
            CutLengthThreshold=0,
            StorageAgeTimeoutHours=self.config.storage_age_timeout_hours,
            CutAndPairTimeoutHours=self.config.cut_and_pair_timeout_hours,
        )
        match_req = MatchRequest(FilterRules=[rule], InventoryDataList=pool)
        result = self.pairer.run(match_req, client_ip="cutting_v4_gate", save_files=False, cutting_short_ids={short_bar.CrystalBarNo})
        sid = short_bar.CrystalBarNo
        for p in result.data.pairs:
            if p.CrystalBarNo1 == sid or p.CrystalBarNo2 == sid:
                return True
        return False

    def _plan_passes_v4_pair_gate(
        self,
        plan: RawBarCuttingPlan,
        raw: RawBar,
        tid: str,
        warehouse: List[InventoryBar],
        eligible_orders: List[ProductionOrder],
        remaining: Dict,
        spec: str,
        spec_orders: Optional[List[ProductionOrder]] = None,
    ) -> bool:
        """
        本规格仍有配棒需求时：方案中每根可用短棒须能通过一期 V4 与立库配对；
        无配棒需求时不拦截。
        """
        lo = self.config.cutting.min_usable_short
        shorts = [s for s in plan.Segments if s.SegType == "short" and s.SegLength >= lo]
        if not shorts:
            return True
        orders_for_pair = spec_orders if spec_orders is not None else eligible_orders
        if not self._spec_has_pair_demand(orders_for_pair, remaining, spec):
            return True
        ref = self._pick_order_for_v4_gate(eligible_orders, remaining)
        if ref is None:
            return True
        for seg in shorts:
            if not self._v4_short_can_pair(raw, seg, tid, warehouse, ref):
                return False
        return True

    # ================================================================
    # 配棒整合 (桥接到V4Engine)
    # ================================================================

    def _run_pairing(
        self,
        order: ProductionOrder,
        produced_shorts: List[InventoryBar],
        avail_inv: List[InventoryBar],
        remaining: Dict[str, Dict[str, int]],
        tid: str,
    ) -> tuple:
        """
        构造 FilterRule + MatchRequest → V4Engine.run()
        返回 (pairs, unmatched, updated_avail_inv)

        划线短棒在直接配棒(_greedy)时不做直径检查(ADiameter/BDiameter为None,_ckdia跳过)。
        一开多截断(_cut/_dcut)时，V4Engine._ckdia 通过 _raw_dia_A/_raw_dia_B 字段
        使用毛棒 MmaxDiameter/MminDiameter 做检查。
        """
        # 从排产单构造 FilterRule
        rule = FilterRule(
            Specification=order.Specification,
            FinishedProductTolerance=order.LengthMax,
            FinishedProductTolerance2=order.LengthMin,
            DiameterDifference=self.config.cutting.diameter_diff_max,
            AutoGlueMinLength=self.config.cutting.auto_glue_min_length,
            CutLengthThreshold=0,
            StorageAgeTimeoutHours=self.config.storage_age_timeout_hours,
            CutAndPairTimeoutHours=self.config.cut_and_pair_timeout_hours,
        )

        # 合并产出短棒 + 立库同规格同锁定棒
        pool: List[InventoryBar] = []
        o_lock = self._norm_lock(order.LockReason)

        for bar in avail_inv:
            if (bar.Specification or "").strip() != order.Specification:
                continue
            bar_lock = self._norm_lock(bar.IsLockedReason)
            if o_lock:
                if bar_lock == o_lock:
                    pool.append(bar)
            else:
                if not bar_lock:
                    pool.append(bar)

        cutting_ids: Set[str] = set()
        for bar in produced_shorts:
            if (bar.Specification or "").strip() == order.Specification:
                # 注入毛棒直径到划线短棒（ADiameter=MmaxDiameter, BDiameter=MminDiameter）
                dia_info = self._raw_diameter_map.get(bar.CrystalBarNo)
                if dia_info and bar.ADiameter is None:
                    bar = bar.model_copy(update={
                        "ADiameter": dia_info[0],
                        "BDiameter": dia_info[1],
                    })
                pool.append(bar)
                cutting_ids.add(bar.CrystalBarNo)

        if len(pool) < 2:
            return [], [], avail_inv

        match_req = MatchRequest(FilterRules=[rule], InventoryDataList=pool)
        result = self.pairer.run(match_req, client_ip="scheduling_engine", save_files=False, cutting_short_ids=cutting_ids)

        used_ids: Set[str] = set()
        for p in result.data.pairs:
            used_ids.add(p.CrystalBarNo1)
            used_ids.add(p.CrystalBarNo2)

        # 更新配棒需求
        remaining[order.OrderNo]["pair"] = max(
            0, remaining[order.OrderNo]["pair"] - len(result.data.pairs)
        )

        # 从可用库存中移除已用的
        updated_inv = [b for b in avail_inv if b.CrystalBarNo not in used_ids]

        for bar_id in used_ids:
            self.orders_by_paired_bar[bar_id].add(order.OrderNo)
        self.unmatched_by_order[order.OrderNo].extend(row.model_dump() for row in result.data.unmatchedrod)
        return list(result.data.pairs), list(result.data.unmatchedrod), updated_inv

    # ================================================================
    # 辅助方法
    # ================================================================

    def _validate_orders(self, orders: List[ProductionOrder]):
        """校验排产单：OrderNo唯一 + 联合唯一性 + 同产品同锁定最多一个强制"""
        seen_nos = set()
        seen = set()
        force_keys = set()
        for o in orders:
            # OrderNo 唯一性检查
            if o.OrderNo in seen_nos:
                raise ValueError(f"排产单号重复: {o.OrderNo}")
            seen_nos.add(o.OrderNo)

            # 需求量检查
            if o.WholeBarCount == 0 and o.PairBarCount == 0:
                logger.warning(f"[校验] 排产单 {o.OrderNo} 的整棒和配棒需求量均为0")

            # 联合唯一性检查
            key = (o.Specification, self._norm_lock(o.LockReason), o.LengthMin, o.LengthMax, o.ForcePriority)
            if key in seen:
                raise ValueError(f"排产单重复: {o.OrderNo} (Spec={o.Specification}, Range={o.LengthMin}-{o.LengthMax})")
            seen.add(key)

            if o.ForcePriority:
                fk = (o.Specification, self._norm_lock(o.LockReason))
                if fk in force_keys:
                    raise ValueError(
                        f"同产品{o.Specification}+锁定原因'{o.LockReason}'下只允许一个强制优先，"
                        f"冲突排产单: {o.OrderNo}"
                    )
                force_keys.add(fk)

    def _match_raws_to_order(self, raws: List[RawBar], order: ProductionOrder) -> List[RawBar]:
        """筛选可服务指定排产单的毛棒"""
        result = []
        o_lock = self._norm_lock(order.LockReason)
        for r in raws:
            if r.Specification != order.Specification:
                continue
            r_lock = self._norm_lock(r.LockReason)
            if r_lock:
                if r_lock == o_lock:
                    result.append(r)
            else:
                result.append(r)
        return result

    def _match_orders_to_raw(self, orders: List[ProductionOrder], raw: RawBar) -> List[ProductionOrder]:
        """筛选毛棒可服务的排产单"""
        result = []
        r_lock = self._norm_lock(raw.LockReason)
        for o in orders:
            if o.Specification != raw.Specification:
                continue
            o_lock = self._norm_lock(o.LockReason)
            if r_lock:
                if r_lock == o_lock:
                    result.append(o)
            else:
                result.append(o)
        return result

    def _seg_to_inventory_bar(self, raw: RawBar, seg, tid: str) -> InventoryBar:
        """将划线产出的短棒转为 InventoryBar 格式。
        ADiameter/BDiameter 不填：直接配棒(_greedy)时跳过直径检查。
        毛棒直径通过 _raw_diameter_map 传递给 _cut/_dcut 做一开多截断检查。
        """
        return InventoryBar(
            CrystalBarNo=_short_bar_id(raw.BarCode, seg.SegIndex, tid),
            IsVirtualWarehouseBar=0,
            ProductCode=raw.ProductCode,
            ProductName=raw.ProductName,
            StorageLocation=None,
            Specification=raw.Specification,
            Model=None,
            Grade=None,
            Length=seg.SegLength,
            ContourStatus="合格",
            IsLocked=1 if raw.LockReason else 0,
            IsLockedReason=raw.LockReason,
            StockInTime=datetime.now(TZ8).strftime("%Y-%m-%d %H:%M:%S"),
        )

    # 毛棒直径映射在 __init__ 中初始化

    def _register_short_diameter(self, raw: RawBar, seg, tid: str):
        """记录划线短棒对应的毛棒直径，供一开多截断时检查"""
        if raw.MmaxDiameter is not None and raw.MmaxDiameter > 0:
            short_id = _short_bar_id(raw.BarCode, seg.SegIndex, tid)
            self._raw_diameter_map[short_id] = (raw.MmaxDiameter, raw.MminDiameter)

    def _inv_to_dicts(self, inv_bars: List[InventoryBar], spec: str) -> List[dict]:
        """库存转dict列表(用于评分)"""
        result = []
        for b in inv_bars:
            if (b.Specification or "").strip() == spec:
                result.append(self._inv_bar_to_dict(b))
        return result

    def _inv_bar_to_dict(self, b: InventoryBar) -> dict:
        return {
            "CrystalBarNo": b.CrystalBarNo,
            "Specification": (b.Specification or "").strip(),
            "Length": b.Length,
            "ContourStatus": b.ContourStatus,
            "ADiameter": b.ADiameter,
            "BDiameter": b.BDiameter,
        }

    def _calc_fulfillments(
        self, orders: List[ProductionOrder],
        remaining: Dict[str, Dict[str, int]],
    ) -> List[OrderFulfillment]:
        """计算各排产单达成情况"""
        result = []
        for o in orders:
            rem = remaining.get(o.OrderNo, {"whole": o.WholeBarCount, "pair": o.PairBarCount})
            whole_alloc = o.WholeBarCount - rem["whole"]
            pair_alloc = o.PairBarCount - rem["pair"]

            whole_rate = whole_alloc / o.WholeBarCount if o.WholeBarCount > 0 else 0.0
            pair_rate = pair_alloc / o.PairBarCount if o.PairBarCount > 0 else 0.0
            total_demand = o.WholeBarCount + o.PairBarCount
            total_alloc = whole_alloc + pair_alloc
            overall_rate = total_alloc / total_demand if total_demand > 0 else 0.0

            result.append(OrderFulfillment(
                OrderNo=o.OrderNo,
                Specification=o.Specification,
                LengthRange=f"{o.LengthMin:.0f}-{o.LengthMax:.0f}",
                ForcePriority=o.ForcePriority,
                WholeBarDemand=o.WholeBarCount,
                WholeBarAllocated=max(0, whole_alloc),
                PairBarDemand=o.PairBarCount,
                PairBarAllocated=max(0, pair_alloc),
                WholeFulfillmentRate=round(max(0, whole_rate), 4),
                PairFulfillmentRate=round(max(0, pair_rate), 4),
                OverallFulfillmentRate=round(max(0, overall_rate), 4),
            ))
        return result

    @staticmethod
    def _norm_lock(reason) -> str:
        if reason is None:
            return ""
        s = str(reason).strip()
        if s in ("", "NULL", "NaN", "nan", "/", "None"):
            return ""
        return s

def _norm_lock(reason) -> Optional[str]:
    """标准化锁定原因，空值返回None"""
    if reason is None:
        return None
    s = str(reason).strip()
    if s in ("", "NULL", "NaN", "nan", "/", "None"):
        return None
    return s


def _convert_scheduling_rules(rules: List[SchedulingRule]) -> List[ProductionOrder]:
    """SchedulingRuleList → ProductionOrder 列表"""
    orders = []
    for r in rules:
        force = r.MandatoryPriority in ("是", "true", "True", "1", "yes")
        orders.append(ProductionOrder(
            OrderNo=r.Schedulingnumber,
            Specification=r.Specification,
            PNType=r.Model or "N",
            LengthMin=r.FinishedProductTolerance2,
            LengthMax=r.FinishedProductTolerance,
            WholeBarCount=r.WholeStickNum,
            PairBarCount=r.MatchingRodNum,
            ForcePriority=force,
            LockReason=_norm_lock(r.IsLockedReason),
        ))
    return orders


def _convert_raw_bars(
    items: List[RawBarInventoryItem],
    diameter_diff_max: float = 2.5,
) -> List[RawBar]:
    """RawBarInventoryList → RawBar 列表
    - TotalLength 取 min(EqualDiameterLength, DislocationFreeLength)（以无位错长度为划线基础）
    - 毛棒自身直径差超标时跳过
    """
    bars = []
    for item in items:
        # 字段语义兼容:
        # - 新语义: MSpecification=规格, MModel=型号
        # - 旧语义: MModel=规格（当 MSpecification 为空时回退）
        raw_spec = (item.MSpecification or "").strip()
        if not raw_spec:
            raw_spec = (item.MModel or "").strip()
        if not raw_spec:
            logger.warning(f"[毛棒规格缺失] {item.MCrystalBarNo}: MSpecification/MModel 均为空, 跳过")
            continue

        # 毛棒直径差校验: MmaxDiameter - MminDiameter 不得超过 diameter_diff_max
        if item.MmaxDiameter is not None and item.MminDiameter is not None:
            dia_diff = abs(item.MmaxDiameter - item.MminDiameter)
            if dia_diff > diameter_diff_max:
                logger.warning(
                    f"[毛棒直径差超标] {item.MCrystalBarNo}: "
                    f"直径差{dia_diff:.2f}mm > 上限{diameter_diff_max}mm, 跳过"
                )
                continue

        # TotalLength 取 min(等径长度, 无位错长度)
        total_length = item.EqualDiameterLength
        if item.DislocationFreeLength is not None and item.DislocationFreeLength > 0:
            total_length = min(item.EqualDiameterLength, item.DislocationFreeLength)

        bars.append(RawBar(
            BarCode=item.MCrystalBarNo,
            TotalLength=total_length,
            ProductCode=item.MProductCode,
            ProductName=item.MProductName,
            Specification=raw_spec,
            LockReason=_norm_lock(item.IsLockedReason),
            DislocationFreeLength=item.DislocationFreeLength,
            MmaxDiameter=item.MmaxDiameter,
            MminDiameter=item.MminDiameter,
        ))
    return bars

def _apply_equipment_rules(rules: List[EquipmentCuttingRule], config: SchedulingConfig):
    """将设备开段规则应用到配置（运行时覆盖）"""
    for rule in rules:
        name = rule.JDEquipmentNumber.strip()
        if name in ("七刀", "九刀"):
            config.equipment.multi_station_max_segs = rule.DrawLineNum
            if rule.MaxEqualDiameterLength > 0:
                config.equipment.single_station_threshold = rule.MaxEqualDiameterLength
        elif name == "单刀":
            config.equipment.single_station_max_segs = rule.DrawLineNum
        # WastageLength: 每段损失长度覆盖 kerf_loss（None 表示不覆盖，使用系统默认值）
        if rule.WastageLength is not None:
            config.cutting.kerf_loss = rule.WastageLength


def _cut_balance(source_length: Decimal, pieces: List[Decimal], width: Decimal):
    """Separate adjacent pieces and saw off any positive residual at the end."""
    cuts = len(pieces) - 1
    tail = source_length - sum(pieces) - cuts * width
    if tail > 0:
        cuts += 1
        tail -= width
    return cuts, cuts * width, max(Decimal(0), tail), max(Decimal(0), -tail)


def _mm_text(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _pairing_cut_balance(result: SchedulingResult, inventory_rows: List[dict], width: Decimal):
    allocations = defaultdict(list)
    for pair in result.pairs:
        for bar, length, flag in (
            (pair.CrystalBarNo1, pair.Length1, pair.IsOneCutMultipleBar1),
            (pair.CrystalBarNo2, pair.Length2, pair.IsOneCutMultipleBar2),
        ):
            allocations[bar].append((Decimal(str(length)), flag))

    sources = defaultdict(set)
    for row in inventory_rows:
        bar = row["CrystalBarNo"]
        if bar in allocations:
            sources[bar].add(Decimal(str(row["Length"])))
    for plan in result.CuttingPlans:
        for segment in plan.Segments:
            if segment.SegType == "short":
                bar = _short_bar_id(plan.RawBarCode, segment.SegIndex, result.TaskId)
                if bar in allocations:
                    sources[bar].add(Decimal(str(segment.SegLength)))

    ledger = []
    for bar, allocation in allocations.items():
        if len(sources[bar]) != 1:
            raise ValueError(f"Expected one source length for paired bar {bar}")
        source_length, = sources[bar]
        pieces = [length for length, _ in allocation]
        cuts, loss, waste, deficit = _cut_balance(source_length, pieces, width)
        ledger.append(dict(bar=bar, source_length=str(source_length), pieces=list(map(str, pieces)),
                           cut_flags=[flag for _, flag in allocation], cut_count=cuts,
                           required_kerf_loss=str(loss), net_waste=str(waste), kerf_deficit_mm=str(deficit)))
    return ledger


def main(context):
    tables = context["inputs"]
    rules = [SchedulingRule(**row) for row in tables["orders"]]
    limit = min((r.DiameterDifference for r in rules if r.DiameterDifference is not None), default=2.5)
    raw_bars = _convert_raw_bars([RawBarInventoryItem(**row) for row in tables["raw_bars"]], limit)
    config = SchedulingConfig()
    _apply_equipment_rules([EquipmentCuttingRule(**row) for row in tables["equipment_rules"]], config)
    engine = SchedulingEngine(config)
    response = engine.run(SchedulingRequest(
        Orders=_convert_scheduling_rules(rules), RawBars=raw_bars,
        InventoryBars=[InventoryBar(**row) for row in tables["inventory_bars"]],
    ))
    if not response.success:
        raise ValueError(response.message)
    result = response.data
    lengths = {bar.BarCode: Decimal(str(bar.TotalLength)) for bar in raw_bars}
    kerf_per_cut = Decimal(str(config.cutting.kerf_loss))
    plans = []
    primary_deficits_by_order = defaultdict(list)
    for plan in result.CuttingPlans:
        segments = [seg.SegLength for seg in plan.Segments]
        raw_length = lengths.pop(plan.RawBarCode)
        if not segments or Decimal(str(plan.TotalLength)) != raw_length:
            raise ValueError(f"Invalid cutting plan for {plan.RawBarCode}")
        pieces = [Decimal(str(length)) for length in segments]
        cut_count, kerf_loss, waste, deficit = _cut_balance(raw_length, pieces, kerf_per_cut)
        if raw_length + deficit != sum(pieces) + kerf_loss + waste:
            raise ValueError(f"Length conservation failed for {plan.RawBarCode}")
        plans.append(dict(bar=plan.RawBarCode, raw_bar_length=plan.TotalLength, segments=segments,
                          cut_count=cut_count, kerf_loss=_mm_text(kerf_loss), waste=_mm_text(waste),
                          kerf_deficit_mm=str(deficit),
                          engine_waste_length=str(plan.WasteLength)))
        if deficit > 0:
            detail = dict(bar=plan.RawBarCode, source_length=str(raw_length), pieces=list(map(str, pieces)),
                          required_kerf_loss=_mm_text(kerf_loss), kerf_deficit_mm=str(deficit))
            order_nos = set(plan.OrderNosUsed)
            order_nos.update(seg.TargetOrderNo for seg in plan.Segments if seg.TargetOrderNo is not None)
            for order_no in order_nos:
                primary_deficits_by_order[order_no].append(detail)

    pairing_balance = _pairing_cut_balance(result, tables["inventory_bars"], kerf_per_cut)
    secondary_deficits_by_order = defaultdict(list)
    for balance in pairing_balance:
        if Decimal(balance["kerf_deficit_mm"]) > 0:
            detail = {key: balance[key] for key in ("bar", "source_length", "pieces", "required_kerf_loss", "kerf_deficit_mm")}
            for order_no in engine.orders_by_paired_bar[balance["bar"]]:
                secondary_deficits_by_order[order_no].append(detail)

    records = []
    for index, row in enumerate(result.Fulfillments):
        unmet = row.WholeBarAllocated < row.WholeBarDemand or row.PairBarAllocated < row.PairBarDemand
        unmatched = engine.unmatched_by_order.get(row.OrderNo, [])
        primary = primary_deficits_by_order[row.OrderNo]
        secondary = secondary_deficits_by_order[row.OrderNo]
        reason = None
        if unmet:
            reason = "unfulfilled_order"
        elif primary:
            reason = "primary_cut_kerf_deficit"
        elif secondary:
            reason = "secondary_cut_kerf_deficit"
        elif unmatched:
            reason = "unmatched_rod"
        records.append(dict(row.model_dump(), source_row_index=index, unmatchedrod=unmatched,
                            kerf_deficit_bars=primary + secondary, quarantined=reason is not None, quarantine_reason=reason))
    output = Path(context["output_dir"])
    pairs = [pair.model_dump() for pair in result.pairs]
    paths = {}
    for name, items, fields in (
        ("cutting_plans", plans, ["bar", "raw_bar_length", "segments", "kerf_loss", "waste",
                                  "cut_count", "engine_waste_length", "kerf_deficit_mm"]),
        ("pairing_results", pairs, list(PairItem.model_fields)),
        ("fulfillment_summary", [row.model_dump() for row in result.Fulfillments], list(OrderFulfillment.model_fields)),
    ):
        paths[name] = name + ".csv"
        with (output / paths[name]).open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(items)
    report = result.model_dump(exclude={"Timestamp", "TaskId"})
    report["length_balance"] = plans
    report["pairing_cut_balance"] = pairing_balance
    paths["schedule_report"] = "schedule_report.json"
    (output / paths["schedule_report"]).write_text(json.dumps(report, ensure_ascii=False, allow_nan=False), encoding="utf8")
    return dict(records=records, _lilies_source_table="orders", **paths)
