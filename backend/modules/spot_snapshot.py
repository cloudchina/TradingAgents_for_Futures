#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生意社(100ppi) 现货 / 主力合约快照（带 akshare 名称容错）

为什么要单独包一层
------------------
akshare.futures_spot_price 内部用固定名单把生意社表格里的中文品种名翻译成期货代码
（akshare.futures.symbol_var.chinese_to_english）。生意社会不断增加新品种（例如
「氢氧化锂」），只要 akshare 名单还没收录该名称，整张当日快照就会直接抛：

    ValueError: '氢氧化锂' is not in list

而 futures_spot_price 把这个解析异常当成网络故障，对同一日期重试 5 次后放弃，
并打印「您的地址被网站墙了」，于是主力合约/基差更新会反复失败且非常慢。

本模块给 chinese_to_english 打一个容错补丁：名单外的名称返回空代码，
akshare 之后会按调用方传入的品种清单把该行过滤掉（不在本系统交易清单内的品种直接忽略），
其余品种不受影响。
"""
from __future__ import annotations

import pandas as pd
from loguru import logger

_PATCHED = False


def install_spot_name_patch() -> None:
    """允许生意社表格出现 akshare 未收录的现货品种名（跳过而不是整表失败）。"""
    global _PATCHED
    if _PATCHED:
        return
    from akshare.futures import futures_basis

    original = futures_basis.chinese_to_english

    def tolerant(chinese_var: str) -> str:
        try:
            return original(chinese_var)
        except ValueError:
            logger.debug(f"生意社现货表含未收录品种「{chinese_var}」，不在本系统交易清单内，已跳过")
            return ""

    futures_basis.chinese_to_english = tolerant
    _PATCHED = True
    logger.debug("已启用生意社现货名称容错补丁")


def fetch_spot_snapshot(date_str: str) -> pd.DataFrame:
    """获取指定交易日（YYYYMMDD）的现货价格与主力合约快照；无数据时返回空表。"""
    import akshare as ak

    install_spot_name_patch()
    df = ak.futures_spot_price(date_str)
    return df if df is not None else pd.DataFrame()
