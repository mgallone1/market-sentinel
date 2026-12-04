import os
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from quant.research import funding_carry_check as fc  # noqa: E402


def test_bootstrap_positive_and_negative():
    idx = pd.date_range("2025-01-01", periods=120, freq="D")
    assert fc.bootstrap_blocks(pd.Series(0.001, index=idx))["p_mean_gt_0"] == 1.0
    assert fc.bootstrap_blocks(pd.Series(-0.001, index=idx))["p_mean_gt_0"] == 0.0


def test_passes_needs_positive_net_and_confidence():
    assert fc.passes({"net": 10, "bootstrap": {"p_mean_gt_0": 0.97}})
    assert not fc.passes({"net": 10, "bootstrap": {"p_mean_gt_0": 0.90}})
    assert not fc.passes({"net": -1, "bootstrap": {"p_mean_gt_0": 0.99}})


def test_split_and_variants_fixed():
    assert fc.SPLIT == "2025-07-01" and set(fc.VARIANTS) == {"A_taker", "B_maker"}
