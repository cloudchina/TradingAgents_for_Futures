"""应用配置管理"""
import os
from pathlib import Path
from pydantic_settings import BaseSettings
from pydantic import Field


class Settings(BaseSettings):
    """全局配置"""

    # API配置
    DASHSCOPE_API_KEY: str = Field(default="", description="百炼API密钥")
    BAILIAN_BASE_URL: str = Field(
        default="https://llm-4l8sihiptwf8zykd.cn-beijing.maas.aliyuncs.com/compatible-mode/v1",
        description="百炼基础URL",
    )
    SERPER_API_KEY: str = Field(default="", description="Serper API密钥")

    # LLM 运行时配置（前端「LLM 配置」页面可热改，无配置时以下面三项为默认值）
    LLM_MODEL: str = Field(default="qwen-plus", description="默认LLM模型名称")
    LLM_CONFIG_PATH: str = Field(
        default="",
        description="LLM运行时配置文件路径，默认 <DATA_ROOT_DIR>/../../config/llm_config.json",
    )

    # SMTP 邮件配置（auto_email 自动发送使用；普通配置放 backend/.env 即可，系统环境变量可覆盖）
    SMTP_HOST: str = Field(default="", description="SMTP 服务器地址，如 smtp.qq.com")
    SMTP_PORT: int = Field(default=465, description="SMTP 端口（465=SSL；587/25=STARTTLS）")
    SMTP_USER: str = Field(default="", description="SMTP 发件账号")
    SMTP_PASSWORD: str = Field(default="", description="SMTP 授权码/密码")
    SMTP_FROM: str = Field(default="", description="SMTP 发件人显示地址（可选，默认同 SMTP_USER）")
    SMTP_TO: str = Field(default="", description="SMTP 收件人，多个用逗号/分号分隔")

    # 服务配置
    HOST: str = Field(default="0.0.0.0", description="服务监听地址")
    PORT: int = Field(default=8000, description="服务端口")
    DEBUG: bool = Field(default=True, description="调试模式")

    # 数据路径
    DATA_ROOT_DIR: str = Field(default="/app/data/qihuo/database", description="数据根目录")
    RESULTS_DIR: str = Field(default="/app/data/qihuo/trading_agents_results", description="结果目录")
    LOGS_DIR: str = Field(default="/app/data/logs", description="日志目录")
    CACHE_DIR: str = Field(default="/app/data/qihuo/cache/analysis", description="缓存目录")
    # 【三评 / 阶段1】记忆库目录；留空则运行时 fallback 到 <DATA_ROOT_DIR>/../memory
    # 本地开发时必须在 backend/.env 改写为本地路径，否则 Windows 会把 /app/data/... 解析为 C:\app\data\...
    MEMORY_DIR: str = Field(default="", description="记忆库目录；空=fallback 到 <DATA_ROOT_DIR>/../memory")

    # 【阶段4】复盘回填调度（ScheduledBackfillRunner）
    MEMORY_BACKFILL_ENABLED: bool = Field(default=True, description="启动时自动拉起复盘回填调度")
    # 【三评 K】默认 21:00：需晚于定时分析（默认 20:00），否则当天 episode 还没写完就回填
    MEMORY_BACKFILL_TIME: str = Field(default="21:00", description="每日回填触发时间 HH:MM")

    # 趋势关键位置（日K/60分钟K 位置判断 + 命中跟踪）定时刷新
    POSITION_SCHEDULE_ENABLED: bool = Field(
        default=True, description="启动时自动拉起趋势关键位置定时刷新"
    )
    # 19:30：数据更新（19:00）先跑，位置刷新随后进行，避免同时打满 akshare 限速
    POSITION_SCHEDULE_TIME: str = Field(
        default="19:30", description="趋势关键位置每日刷新时间 HH:MM"
    )

    # 人工定向盯盘（趋势证伪监督，见设计文档第 11~12 章）
    POSITION_MONITOR_ENABLED: bool = Field(
        default=True, description="是否启动人工盯盘调度"
    )
    POSITION_MONITOR_INTERVAL_MINUTES: int = Field(
        default=5, description="交易时段盯盘轮询间隔（分钟，按整点网格对齐）"
    )
    POSITION_MONITOR_SESSION_WINDOWS: str = Field(
        default="09:00-15:00,21:00-02:30",
        description="交易时段窗口：日盘 09:00-15:00、夜盘 21:00-次日02:30；开始计入、结束暂停",
    )
    POSITION_MONITOR_ALERT_CHANNELS: str = Field(
        default="inapp,email", description="提醒渠道：inapp 站内 / email 邮件（webhook 预留）"
    )
    POSITION_MONITOR_DEFAULT_ACTION_MODE: str = Field(
        default="notify", description="新建盯盘项默认动作模式：notify / auto_close / auto_reverse"
    )
    POSITION_MONITOR_DEFAULT_REVERSE_MODE: str = Field(
        default="conservative", description="默认反手策略：conservative / immediate"
    )
    POSITION_MONITOR_AUTO_EXECUTE_ENABLED: bool = Field(
        default=False, description="自动执行总闸；关闭时即使单项选择 auto_* 也只生成指令与提醒"
    )
    POSITION_MONITOR_EXECUTION_ADAPTER: str = Field(
        default="signal", description="执行适配器：signal（仅指令）/ paper（模拟台账）/ live（二期，未实现）"
    )
    POSITION_MONITOR_WEAKENED_ALERT: bool = Field(
        default=False, description="预警（单影线/破5或10EMA）是否也推送提醒"
    )
    POSITION_MONITOR_ALLOW_OUTSIDE_SESSION_EXECUTE: bool = Field(
        default=False, description="非交易时段证伪是否允许立即执行（默认仅提醒/挂起）"
    )
    POSITION_MONITOR_ACTION_RETRY: int = Field(
        default=3, description="动作执行失败重试次数（一期 Signal/Paper 预留）"
    )
    POSITION_MONITOR_STALE_MINUTES: int = Field(
        default=30, description="超过该分钟数未成功评估，页面标记数据延迟"
    )

    # 每日数据更新：19:00 逐模块串行增量（只补缺失日期），与位置刷新、AI 分析错峰
    DATA_UPDATE_SCHEDULE_ENABLED: bool = Field(
        default=True, description="启动时自动拉起每日数据更新调度"
    )
    DATA_UPDATE_SCHEDULE_TIME: str = Field(
        default="19:00", description="数据更新每日触发时间 HH:MM"
    )

    # 事件雷达新闻采集：整点抓取最新新闻并重建事件
    EVENT_NEWS_SCHEDULE_ENABLED: bool = Field(
        default=True, description="启动时自动拉起事件雷达新闻采集调度"
    )
    EVENT_NEWS_INTERVAL_MINUTES: int = Field(
        default=60, description="新闻采集间隔（分钟，按整点对齐）"
    )
    EVENT_NEWS_DAYS: int = Field(
        default=2, description="每次采集回溯天数（重复数据由新闻库去重）"
    )
    EVENT_NEWS_SOURCES: str = Field(
        default="cctv,wscn,flash,gdelt", description="采集数据源，逗号分隔"
    )

    # 事件盘中提醒：日盘/夜盘每 N 分钟检查一次映射品种波动，超阈值提升事件强度并提醒
    EVENT_ALERT_ENABLED: bool = Field(
        default=True, description="启动时自动拉起事件盘中提醒调度"
    )
    EVENT_ALERT_INTERVAL_MINUTES: int = Field(
        default=60, description="盘中检查间隔（分钟）"
    )

    # 系统配置
    DEFAULT_DAYS_BACK: int = Field(default=3, description="默认回溯天数")
    MAX_NEWS_PER_CATEGORY: int = Field(default=50, description="每类最大新闻数")
    REQUEST_DELAY: float = Field(default=1.0, description="API请求间隔(秒)")

    class Config:
        env_file = ".env"
        case_sensitive = True


settings = Settings()


def get_data_path(*parts: str) -> Path:
    """获取数据目录下的路径"""
    return Path(settings.DATA_ROOT_DIR) / Path(*parts)


def get_results_path(*parts: str) -> Path:
    """获取结果目录下的路径"""
    return Path(settings.RESULTS_DIR) / Path(*parts)


def get_cache_path(*parts: str) -> Path:
    """获取缓存目录下的路径"""
    return Path(settings.CACHE_DIR) / Path(*parts)


def get_memory_dir() -> Path:
    """【三评 / 阶段1】获取记忆库目录。

    优先用 settings.MEMORY_DIR；为空时 fallback 到 <DATA_ROOT_DIR>/../memory
    （即 Docker 内 /app/data/qihuo/memory，落在 futures-data 命名卷内）。
    """
    if settings.MEMORY_DIR:
        return Path(settings.MEMORY_DIR)
    return Path(settings.DATA_ROOT_DIR).parent / "memory"


def get_memory_path(*parts: str) -> Path:
    """获取记忆库目录下的路径"""
    return get_memory_dir() / Path(*parts)
