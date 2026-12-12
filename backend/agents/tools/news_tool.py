"""新闻事件检索工具：统一走本地新闻事件库

数据来源：modules.news_hub 归档的新闻联播 / 财经快讯 / 华尔街见闻 / GDELT，
以及由这些新闻聚合出的事件节点（含阶段、强度、事件后冲击波动）。

说明：
- 旧实现走 TianAPI/上海金属网实时接口，只有当日数据、无法回溯；
  P2 起分析模块的新闻证据统一从事件库取，库为空时才回退旧源；
- 输出直接拼进分析师提示词，控制在十几行以内。
"""
from loguru import logger

# 品种名简称（去掉交易所前缀），用于提升全文检索命中率
_PREFIXES = ("沪", "郑", "连")
# 带交易所前缀后的常用市场写法（沪金 → 黄金、沪银 → 白银）
_ALIASES = {"金": "黄金", "银": "白银"}


def _resolve_name(symbol: str) -> str:
    """由 symbol（如 AU）拿中文名（如 沪金）。拿不到就用 symbol 本身。"""
    try:
        # 延迟导入，避免与 services 包循环导入
        from services.commodity_service import commodity_service
        info = commodity_service.get_commodity(symbol)
        if info and info.get("name"):
            return info["name"]
    except Exception as e:
        logger.warning(f"解析品种名失败 {symbol}: {e}")
    return symbol


def _search_terms(name: str) -> list[str]:
    """全文检索词：原名 → 市场常用写法 → 去前缀简称。"""
    terms = [name]
    for prefix in _PREFIXES:
        if name.startswith(prefix) and len(name) > len(prefix):
            short = name[len(prefix):]
            alias = _ALIASES.get(short)
            if alias:
                terms.append(alias)
            if short not in terms:
                terms.append(short)
            break
    return terms


def _search_event_hub(symbol: str, name: str, max_items: int) -> str:
    """从本地事件库取「事件 + 新闻」，返回格式化文本；无数据返回空串。"""
    from services.event_service import event_service

    lines = []
    events = event_service.search_events(days=30, symbol=symbol, limit=5)
    for event in events.get("events", []):
        strength = f"强度{event['strength']}" if event.get("strength") else "强度待观察"
        move = f"，冲击波动 {event['move_pct']}%" if event.get("move_pct") else ""
        lines.append(
            f"- {event['date']} [{event['stage_label']}·{strength}] "
            f"{event['title']}（{event['article_count']} 篇{move}）"
        )
    if lines:
        lines.insert(0, f"### {symbol} {name} 近期事件（近 30 天）")

    rows = []
    for term in _search_terms(name):
        result = event_service.search_articles(term, days=30, limit=max_items)
        rows = result.get("articles") or []
        if rows:
            break
    if rows:
        lines.append(f"### {symbol} {name} 相关新闻")
        for article in rows:
            snippet = (article.get("summary") or "")[:120]
            suffix = f"：{snippet}" if snippet else ""
            lines.append(
                f"- {str(article.get('published_at'))[:10]} "
                f"[{article.get('source')}] {article.get('title')}{suffix}"
            )

    return "\n".join(lines) + "\n" if lines else ""


def search_news_data(symbol: str, direction: str = "bullish", max_items: int = 5) -> str:
    """搜索某品种近期事件与新闻，返回格式化文本给 LLM。

    Args:
        symbol: 品种代码，如 "AU"
        direction: "bullish"（看多）或 "bearish"（看空），仅回退旧源时影响搜索词
        max_items: 最多返回多少条新闻

    Returns:
        多行文本。无数据时返回说明字符串。
    """
    name = _resolve_name(symbol)
    try:
        result = _search_event_hub(symbol, name, max_items)
    except Exception as e:
        logger.warning(f"事件库检索失败 {symbol} {name}: {e}")
        result = ""

    if result:
        return result

    # 事件库还没有该品种数据（如刚部署、未采集），回退旧实时源
    try:
        from modules.news import search_contract_news
        result = search_contract_news(symbol, name, direction)
    except Exception as e:
        logger.error(f"新闻搜索失败 {symbol} {name} {direction}: {e}")
        return f"[新闻搜索失败] {symbol} {name}: {e}"

    if not result:
        return f"[{symbol} {name}] 近期无相关新闻"
    return result
