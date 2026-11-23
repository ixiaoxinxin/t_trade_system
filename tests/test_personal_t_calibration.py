from personal_t_calibration import apply_personal_calibration


def test_personal_calibration_moves_only_execution_zones():
    levels = {
        "support": 41.68,
        "pressure": 41.92,
        "buy_low": 41.60,
        "buy_high": 41.63,
        "sell_low": 41.92,
        "sell_high": 41.94,
    }
    profile = {
        "个性化权重": 0.15,
        "买区中心修正_pct": -0.05,
        "卖区中心修正_pct": 0.05,
        "区间宽度倍数": 1.05,
        "样本摘要": {"按交易类型": {"日内T": {"样本数": 90}}},
        "交易水平": "优秀",
        "校准结论": "买点略等回落，卖点保留空间。",
    }

    adjusted, meta = apply_personal_calibration(levels, profile)

    assert adjusted["support"] == levels["support"]
    assert adjusted["pressure"] == levels["pressure"]
    assert adjusted["buy_low"] <= levels["buy_low"]
    assert adjusted["buy_high"] <= levels["buy_high"]
    assert adjusted["sell_low"] >= levels["sell_low"]
    assert adjusted["sell_high"] >= levels["sell_high"]
    assert meta["个性化样本数"] == 90
    assert meta["个性化权重"] == 15.0


def test_low_confidence_profile_is_blended_down():
    levels = {"buy_low": 20.00, "buy_high": 20.10, "sell_low": 20.40, "sell_high": 20.50}
    profile = {
        "个性化权重": 0.075,
        "买区中心修正_pct": -0.10,
        "卖区中心修正_pct": 0.10,
        "区间宽度倍数": 1.10,
    }

    adjusted, _ = apply_personal_calibration(levels, profile)

    assert adjusted["buy_low"] == 19.99
    assert adjusted["sell_high"] == 20.51
