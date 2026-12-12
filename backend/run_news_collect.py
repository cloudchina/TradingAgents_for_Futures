"""新闻事件库采集入口（命令行，供首次建库与 cron / 任务计划程序调用）

用法示例：
    # 首次建库：近 90 天全量（新闻联播 + 见闻搜索 + 快讯 + GDELT）
    python run_news_collect.py --days 90

    # 日常增量：每天跑一次，快讯只保留最新，靠每日归档积累
    python run_news_collect.py --days 3

    # 只跑国内源（GDELT 被限流时可跳过）
    python run_news_collect.py --days 90 --sources cctv,wscn,flash

采集完成后会重建近 N 天的事件节点，可直接用 GET /api/events 查询。
"""
import argparse
import sys
from pathlib import Path

# 保证以“仓库根/任意 cwd”运行都能导入 backend 包
_BACKEND_DIR = str(Path(__file__).resolve().parent)
if _BACKEND_DIR not in sys.path:
    sys.path.insert(0, _BACKEND_DIR)

from loguru import logger  # noqa: E402

from core.logging import setup_logging  # noqa: E402
from core.settings import settings  # noqa: E402
from core.net import install_default_timeout  # noqa: E402

setup_logging(logs_dir=settings.LOGS_DIR, console_level="INFO", file_level="DEBUG")
# akshare 内部 requests 不设超时，注入默认超时避免快讯接口卡死
install_default_timeout()

from services.event_service import event_service  # noqa: E402

ALL_SOURCES = ("cctv", "wscn", "flash", "gdelt")


def _print_progress(stage: str, done: int, total: int) -> None:
    if total:
        logger.info(f"[{stage}] {done}/{total}")


def main() -> int:
    parser = argparse.ArgumentParser(description="新闻事件库采集")
    parser.add_argument("--days", type=int, default=3,
                        help="回溯天数；首次建库建议 90")
    parser.add_argument("--sources", type=str, default=",".join(ALL_SOURCES),
                        help="数据源，逗号分隔：cctv,wscn,flash,gdelt")
    args = parser.parse_args()

    sources = [s.strip().lower() for s in args.sources.split(",") if s.strip()]
    unknown = [s for s in sources if s not in ALL_SOURCES]
    if unknown:
        logger.error(f"未知数据源: {unknown}，可选: {list(ALL_SOURCES)}")
        return 2

    logger.info(f"开始采集：近 {args.days} 天，数据源 {sources}")
    stats = event_service.refresh(days=args.days, sources=sources,
                                  progress=_print_progress)

    for name in sources:
        source_stat = stats.get(name) or {}
        logger.info(
            f"{name}: 抓取 {source_stat.get('fetched', 0)} 条 / "
            f"新增 {source_stat.get('inserted', 0)} 条"
            + (f" / 跳过 {source_stat.get('skipped', 0)} 次"
               if source_stat.get("skipped") else "")
        )
    events = stats.get("events") or {}
    logger.info(
        f"事件聚合：扫描 {events.get('articles_scanned', 0)} 篇文章 → "
        f"{events.get('events', 0)} 个事件节点"
    )
    impacts = stats.get("impacts") or {}
    if impacts:
        logger.info(
            f"事件影响：{impacts.get('events', 0)} 个事件 / "
            f"{impacts.get('varieties', 0)} 个品种（窗口未完成 {impacts.get('incomplete', 0)}）"
        )
    logger.info(f"数据库: {event_service.hub.db_path()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
