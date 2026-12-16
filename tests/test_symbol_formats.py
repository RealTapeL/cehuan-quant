"""冻结通用、BaoStock 与每日采集代码格式的既有转换行为。"""

from cehuan.data.canonical import canonical_symbol
from cehuan.data.symbols import canonical_baostock_symbol, canonical_daily_capture_symbol


def test_exchange_conflicts_and_explicit_index_formats_keep_existing_results():
    """显式交易所格式和沪市指数冲突按原有各自契约转换。"""
    assert canonical_symbol("SH000001") == "SH000001"
    assert canonical_symbol("000001.SH") == "000001"
    assert canonical_baostock_symbol("SH.000001") == "SH000001"
    assert canonical_baostock_symbol("000001.SH") == "SH000001"
    assert canonical_daily_capture_symbol("SH.000001") == "SH000001"
    assert canonical_daily_capture_symbol("000001.SH") == "000001"


def test_baostock_ss_alias_and_bj_dot_prefix_keep_existing_results():
    """BaoStock 规范器保留 SS 别名与 BJ 点号前缀支持。"""
    assert canonical_baostock_symbol("600519.SS") == "SH600519"
    assert canonical_baostock_symbol("bj.830799") == "BJ830799"
    assert canonical_daily_capture_symbol("bj.830799") == "BJ.830799"


def test_provider_and_generic_formats_are_locked_independently():
    """常见股票、指数代码格式按三个旧入口的输出锁定。"""
    assert canonical_symbol("600519") == "SH600519"
    assert canonical_symbol("000001.SZ") == "SZ000001"
    assert canonical_symbol("830799.BJ") == "BJ830799"
    assert canonical_baostock_symbol("sh.000300") == "SH000300"
    assert canonical_daily_capture_symbol("sh.000300") == "SH000300"
    assert canonical_daily_capture_symbol("000300.SH") == "000300"
