"""证券代码格式转换。

本模块提供项目内部证券代码和供应商代码的规范化入口。通用规范化规则
位于 ``canonical.canonical_symbol``；本模块保留不同供应商边界所需的
格式行为，采集器和适配器不再各自维护转换片段。
"""

from __future__ import annotations

import re

from cehuan.data.canonical import canonical_symbol


def canonical_baostock_symbol(value: object) -> str:
    """将 BaoStock 的代码格式转为项目证券代码。

    接受 ``sh.600519``、``SH.600519`` 和 ``600519.SH`` 等格式，
    保留 BaoStock 适配器原有对显式交易所前缀/后缀的处理行为。
    """
    raw = str(value).strip().upper()
    if "." in raw:
        left, right = raw.rsplit(".", 1)
        exchanges = {"SH": "SH", "SS": "SH", "SZ": "SZ", "BJ": "BJ"}
        if left in exchanges and right.isdigit() and len(right) == 6:
            return f"{exchanges[left]}{right}"
        if right in exchanges and left.isdigit() and len(left) == 6:
            return f"{exchanges[right]}{left}"
    return canonical_symbol(raw)


def canonical_daily_capture_symbol(value: object) -> str:
    """按每日采集原有规则规范化供应商代码。

    每日采集明确识别 ``SH.``/``SZ.`` 前缀，其余格式继续交给通用
    规范器；此差异是既有输入契约，调用方应以本函数作为唯一入口。
    """
    raw = str(value).strip().upper()
    match = re.fullmatch(r"(SH|SZ)\.(\d{6})", raw)
    return f"{match.group(1)}{match.group(2)}" if match else canonical_symbol(value)
