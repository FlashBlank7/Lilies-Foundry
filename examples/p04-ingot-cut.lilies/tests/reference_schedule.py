"""Run the original archived banger14 implementation in an isolated fixture directory."""
import sys
from pathlib import Path


def main(directory, request_path, target):
    sys.path.insert(0, str(directory))
    from api_v2 import _apply_equipment_rules, _convert_raw_bars, _convert_scheduling_rules
    from config import SchedulingConfig
    from models import SchedulingRequest, V2SchedulingRequest
    from scheduling_engine import SchedulingEngine

    req = V2SchedulingRequest.model_validate_json(request_path.read_bytes())
    cfg = SchedulingConfig()
    _apply_equipment_rules(req.EquipmentCuttingRuleList, cfg)
    limit = min((r.DiameterDifference for r in req.SchedulingRuleList if r.DiameterDifference is not None), default=2.5)
    result = SchedulingEngine(cfg).run(SchedulingRequest(
        Orders=_convert_scheduling_rules(req.SchedulingRuleList),
        InventoryBars=req.WarehouseInventoryList, RawBars=_convert_raw_bars(req.RawBarInventoryList, limit),
    ))
    assert result.success, result.message
    target.write_text(result.data.model_dump_json(), encoding="utf8")


if __name__ == "__main__":
    main(*map(Path, sys.argv[1:]))
