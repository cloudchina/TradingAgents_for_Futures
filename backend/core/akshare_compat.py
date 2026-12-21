"""akshare 接口名兼容

akshare 1.20.44 起批量重命名了部分接口并直接删除旧名，本地与云端安装的版本
可能不同（云端已升级、本地仍是旧版）。这里统一按「新名优先、旧名兜底」解析，
避免升级后取数链路因 AttributeError 静默失效。

重命名对照：https://akshare.akfamily.xyz/changelog.html
"""
from typing import Any, Callable

# 旧名 -> 新名（akshare 1.20.44）
_RENAMES = {
    "futures_zh_realtime": "futures_zh_realtime_sina",
    "futures_zh_spot": "futures_zh_contract_realtime_sina",
    "stock_info_global_cls": "stock_news_global_cls",
    "stock_info_global_em": "stock_news_global_em",
    "stock_info_global_sina": "stock_news_global_sina",
    "get_futures_daily": "futures_daily",
    "futures_shfe_warehouse_receipt": "futures_warehouse_receipt_shfe",
    "futures_gfex_warehouse_receipt": "futures_warehouse_receipt_gfex",
    "futures_dce_position_rank": "futures_position_rank_dce",
    "futures_dce_position_rank_other": "futures_position_rank_other_dce",
    "get_dce_rank_table": "futures_rank_table_dce",
}


def ak_api(name: str) -> Callable[..., Any]:
    """返回当前 akshare 版本可用的接口函数（新名优先，旧名兜底）。"""
    import akshare as ak

    new_name = _RENAMES.get(name, name)
    for candidate in (new_name, name):
        fn = getattr(ak, candidate, None)
        if callable(fn):
            return fn
    raise AttributeError(f"当前 akshare {ak.__version__} 缺少接口 {name}（新名 {new_name}）")
