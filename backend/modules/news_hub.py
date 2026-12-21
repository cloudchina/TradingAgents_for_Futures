#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新闻归档与全文检索（P0）

职责：
1. 多源采集
   - cctv  : 新闻联播文字稿（政策定调，可按日回溯任意历史日期）
   - wscn  : 华尔街见闻历史搜索（主题检索，可回补历史解读）
   - flash : 财联社 / 东方财富 / 新浪快讯（只返回最新，靠每日归档积累）
   - gdelt : 全球媒体报道（可选，单 IP 限流极严，失败自动跳过）
2. 统一归一化后写入 SQLite，按 (source, 标题指纹) 去重
3. FTS5 + 中文 bigram 索引，支持历史全文检索

设计说明：
- 快讯类接口只给最新数据，因此本模块同时承担「前向归档」职责，越早跑越好；
- 采集失败只记录不抛出，单个数据源异常不影响其它源落库；
- 每条写入都在事务内，进程异常退出不会留下半条记录。
"""
from __future__ import annotations

import hashlib
import html
import re
import sqlite3
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

import httpx
from loguru import logger

from core.settings import settings

_DATA_DIR_NAME = "news"
_DB_NAME = "news.db"

_CCTV_DAY_URL = "https://tv.cctv.com/lm/xwlb/day/{day}.shtml"
_WSCN_SEARCH_API = "https://api-one-wscn.awtmt.com/apiv1/search/article"
_GDELT_DOC_API = "https://api.gdeltproject.org/api/v2/doc/doc"

# 快讯类没有单条链接时回退到栏目页，保证每条记录都可追溯来源
_FLASH_CHANNEL_URL = {
    "cls": "https://www.cls.cn/telegraph",
    "sina": "https://finance.sina.com.cn/7x24/",
}

_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

ProgressFn = Optional[Callable[[str, int, int], None]]

_SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS articles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        source TEXT NOT NULL,
        title TEXT NOT NULL,
        summary TEXT NOT NULL DEFAULT '',
        url TEXT NOT NULL DEFAULT '',
        published_at TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        dedup_key TEXT NOT NULL,
        lang TEXT NOT NULL DEFAULT 'zh',
        domain TEXT NOT NULL DEFAULT '',
        topic_hint TEXT NOT NULL DEFAULT '',
        UNIQUE(source, dedup_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_articles_published ON articles(published_at DESC)",
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts
    USING fts5(seg, tokenize='unicode61')
    """,
    """
    CREATE TABLE IF NOT EXISTS article_topics (
        article_id INTEGER NOT NULL,
        topic_id TEXT NOT NULL,
        PRIMARY KEY (article_id, topic_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        topic_id TEXT NOT NULL,
        topic_name TEXT NOT NULL,
        event_date TEXT NOT NULL,
        title TEXT NOT NULL,
        stage TEXT NOT NULL DEFAULT 'neutral',
        article_count INTEGER NOT NULL DEFAULT 0,
        lead_url TEXT NOT NULL DEFAULT '',
        lead_source TEXT NOT NULL DEFAULT '',
        first_published_at TEXT NOT NULL DEFAULT '',
        strength INTEGER NOT NULL DEFAULT 0,
        strength_rule INTEGER NOT NULL DEFAULT 0,
        strength_days INTEGER NOT NULL DEFAULT 1,
        origin TEXT NOT NULL DEFAULT 'domestic',
        strength_mode TEXT NOT NULL DEFAULT 'close',
        intraday_move_pct REAL NOT NULL DEFAULT 0,
        intraday_date TEXT NOT NULL DEFAULT '',
        intraday_symbol TEXT NOT NULL DEFAULT '',
        driver_symbol TEXT NOT NULL DEFAULT '',
        alerted_at TEXT NOT NULL DEFAULT '',
        move_pct REAL NOT NULL DEFAULT 0,
        impact_date TEXT NOT NULL DEFAULT '',
        impact_window INTEGER NOT NULL DEFAULT 5,
        summary TEXT NOT NULL DEFAULT '',
        key_points TEXT NOT NULL DEFAULT '',
        summary_source TEXT NOT NULL DEFAULT 'rule',
        updated_at TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        UNIQUE(topic_id, event_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_impact (
        event_id INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        entry_date TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ok',
        ret_1d REAL,
        max_abs_ret REAL,
        cum_ret REAL,
        reaction_days INTEGER NOT NULL DEFAULT 1,
        reaction_move REAL,
        vol_before REAL,
        vol_after REAL,
        vol_ratio REAL,
        direction TEXT NOT NULL DEFAULT 'both',
        direction_hit INTEGER,
        window INTEGER NOT NULL DEFAULT 5,
        computed_at TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (event_id, symbol)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_alerts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        alert_date TEXT NOT NULL,
        topic_id TEXT NOT NULL DEFAULT '',
        topic_name TEXT NOT NULL DEFAULT '',
        symbol TEXT NOT NULL DEFAULT '',
        symbol_name TEXT NOT NULL DEFAULT '',
        move_pct REAL NOT NULL DEFAULT 0,
        threshold REAL NOT NULL DEFAULT 5,
        title TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        read_at TEXT NOT NULL DEFAULT '',
        UNIQUE(event_id, alert_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_variety (
        event_id INTEGER NOT NULL,
        symbol TEXT NOT NULL,
        channel TEXT NOT NULL DEFAULT '',
        direction TEXT NOT NULL DEFAULT 'both',
        lag_days INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (event_id, symbol)
    )
    """,
]

# CJK 连续段切重叠 bigram：FTS5 的 unicode61 不切中文，直接用整段会被当成一个词，
# 因此入库和检索都先切成 bigram（“反内卷”→“反内 内卷”），可用 FTS 做中文匹配。
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_WORD_RE = re.compile(r"[a-zA-Z0-9]+")
_TAG_RE = re.compile(r"<[^>]+>")
_PUNCT_RE = re.compile(r"[\s\u3000·、，。！？；：\"'“”‘’（）()\[\]【】<>《》\-—_/\\|,.!?;:]+")


def _backend_dir() -> Path:
    return Path(__file__).resolve().parents[1]


def news_db_path() -> Path:
    """事件库路径：跟随后端 DATA_ROOT_DIR（相对路径按 backend 目录解析）。"""
    root = Path(settings.DATA_ROOT_DIR)
    if not root.is_absolute():
        root = _backend_dir() / root
    return root / _DATA_DIR_NAME / _DB_NAME


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _clean_text(value) -> str:
    """去标签、反转义、压缩空白。"""
    if value is None:
        return ""
    text = _TAG_RE.sub("", str(value))
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _norm_key(text: str) -> str:
    """去重指纹：去掉标点与空白后转小写。"""
    return _PUNCT_RE.sub("", _clean_text(text)).lower()


def _segment(text: str) -> str:
    """中文 bigram + 英文单词，作为 FTS5 的索引/检索词串。"""
    text = text or ""
    tokens: List[str] = []
    for run in _CJK_RUN_RE.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i:i + 2] for i in range(len(run) - 1))
    tokens.extend(word.lower() for word in _WORD_RE.findall(text) if len(word) > 1)
    return " ".join(tokens)


def _parse_dt(value) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if value is None:
        return None
    if hasattr(value, "to_pydatetime"):
        try:
            return value.to_pydatetime().replace(tzinfo=None)
        except Exception:
            return None
    text = str(value).strip()
    if not text or text.lower() in ("nan", "nat", "none"):
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y%m%dT%H%M%SZ"):
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    return None


def _date_range(start: date, end: date) -> Iterable[date]:
    cursor = start
    while cursor <= end:
        yield cursor
        cursor += timedelta(days=1)


class NewsHub:
    """新闻采集 + 归档 + 检索"""

    # ------------------------------------------------------------------ 存储

    def db_path(self) -> Path:
        return news_db_path()

    def connect(self) -> sqlite3.Connection:
        path = self.db_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def init_db(self) -> Path:
        conn = self.connect()
        try:
            for statement in _SCHEMA:
                conn.execute(statement)
            self._migrate(conn)
            conn.commit()
        finally:
            conn.close()
        return self.db_path()

    @staticmethod
    def _migrate(conn: sqlite3.Connection) -> None:
        """给历史库补齐 P1 新增的事件字段（SQLite 不支持 IF NOT EXISTS 加列）。"""
        existing = {row[1] for row in conn.execute("PRAGMA table_info(events)")}
        additions = {
            "lead_source": "TEXT NOT NULL DEFAULT ''",
            "first_published_at": "TEXT NOT NULL DEFAULT ''",
            "strength": "INTEGER NOT NULL DEFAULT 0",
            "strength_rule": "INTEGER NOT NULL DEFAULT 0",
            "strength_days": "INTEGER NOT NULL DEFAULT 1",
            "origin": "TEXT NOT NULL DEFAULT 'domestic'",
            "strength_mode": "TEXT NOT NULL DEFAULT 'close'",
            "intraday_move_pct": "REAL NOT NULL DEFAULT 0",
            "intraday_date": "TEXT NOT NULL DEFAULT ''",
            "intraday_symbol": "TEXT NOT NULL DEFAULT ''",
            "driver_symbol": "TEXT NOT NULL DEFAULT ''",
            "alerted_at": "TEXT NOT NULL DEFAULT ''",
            "move_pct": "REAL NOT NULL DEFAULT 0",
            "impact_date": "TEXT NOT NULL DEFAULT ''",
            "impact_window": "INTEGER NOT NULL DEFAULT 5",
            "summary": "TEXT NOT NULL DEFAULT ''",
            "key_points": "TEXT NOT NULL DEFAULT ''",
            "summary_source": "TEXT NOT NULL DEFAULT 'rule'",
            "updated_at": "TEXT NOT NULL DEFAULT ''",
        }
        added = set()
        for column, ddl in additions.items():
            if column not in existing:
                conn.execute(f"ALTER TABLE events ADD COLUMN {column} {ddl}")
                added.add(column)
                logger.info(f"事件库升级: events 新增列 {column}")
        # 强度语义从「报道数量」改为「事件后品种实际波动」：
        # 旧值迁到 strength_rule 保留参考，strength 归零等待影响计算
        if "strength_rule" in added:
            conn.execute(
                "UPDATE events SET strength_rule = COALESCE(strength, 0), strength = 0"
            )

        # event_impact 补冲击窗口字段（P2 修正：强度改为事件后 1-2 个交易日）
        impact_columns = {row[1] for row in conn.execute("PRAGMA table_info(event_impact)")}
        impact_additions = {
            "reaction_days": "INTEGER NOT NULL DEFAULT 1",
            "reaction_move": "REAL",
        }
        for column, ddl in impact_additions.items():
            if column not in impact_columns:
                conn.execute(f"ALTER TABLE event_impact ADD COLUMN {column} {ddl}")
                logger.info(f"事件库升级: event_impact 新增列 {column}")

    def save_article(
        self,
        conn: sqlite3.Connection,
        *,
        source: str,
        title: str,
        summary: str = "",
        url: str = "",
        published_at: str,
        lang: str = "zh",
        domain: str = "",
        topic_hint: str = "",
    ) -> int:
        """写入一条新闻，已存在则返回 0。"""
        title = _clean_text(title)
        if not title or not published_at:
            return 0
        summary = _clean_text(summary)[:600]
        dedup_key = hashlib.sha1(_norm_key(title).encode("utf-8")).hexdigest()[:16]
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO articles
                (source, title, summary, url, published_at, fetched_at,
                 dedup_key, lang, domain, topic_hint)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (source, title, summary, url, published_at, _now_str(),
             dedup_key, lang, domain, topic_hint),
        )
        if cur.rowcount == 0:
            return 0
        article_id = int(cur.lastrowid)
        conn.execute(
            "INSERT INTO articles_fts(rowid, seg) VALUES (?, ?)",
            (article_id, _segment(f"{title} {summary}")),
        )
        return article_id

    def update_summary(self, conn: sqlite3.Connection, article_id: int, summary: str) -> None:
        summary = _clean_text(summary)[:600]
        if not summary:
            return
        row = conn.execute(
            "SELECT title, summary FROM articles WHERE id = ?", (article_id,)
        ).fetchone()
        if row is None:
            return
        conn.execute("UPDATE articles SET summary = ? WHERE id = ?", (summary, article_id))
        conn.execute(
            "UPDATE articles_fts SET seg = ? WHERE rowid = ?",
            (_segment(f"{row['title']} {summary}"), article_id),
        )

    # ------------------------------------------------------------------ 采集

    def collect_cctv(
        self,
        days: int,
        progress: ProgressFn = None,
        enrich_keywords: Optional[Iterable[str]] = None,
    ) -> Dict:
        """按日抓取新闻联播标题与原文链接；命中主题词时补抓正文摘要。"""
        end = date.today()
        start = end - timedelta(days=max(int(days), 1) - 1)
        keywords = [k for k in (enrich_keywords or []) if k]
        total = (end - start).days + 1
        stat = {"source": "cctv", "fetched": 0, "inserted": 0,
                "enriched": 0, "failed_days": 0}
        conn = self.connect()
        client = httpx.Client(timeout=25, headers=_HEADERS, follow_redirects=True)
        try:
            for index, day in enumerate(_date_range(start, end), start=1):
                try:
                    items = self._fetch_cctv_day(client, day)
                except Exception as e:
                    stat["failed_days"] += 1
                    # 当天节目页要 19:00 之后才生成，之前 404 属正常情况
                    if day == date.today() and "404" in str(e):
                        logger.debug(f"新闻联播 {day} 尚未发布，跳过")
                    else:
                        logger.warning(f"新闻联播 {day} 抓取失败: {e}")
                    if progress:
                        progress("新闻联播", index, total)
                    time.sleep(0.3)
                    continue

                enriched_today = 0
                for item in items:
                    stat["fetched"] += 1
                    published = f"{day.isoformat()} 19:00:00"
                    article_id = self.save_article(
                        conn,
                        source="cctv",
                        title=item["title"],
                        url=item["url"],
                        published_at=published,
                    )
                    if article_id:
                        stat["inserted"] += 1
                    # 只给命中主题词的条目补正文，避免每天多抓十几篇文章页
                    if (article_id and keywords and enriched_today < 8
                            and any(k in item["title"] for k in keywords)):
                        try:
                            content = self._fetch_cctv_content(client, item["url"])
                        except Exception as e:
                            logger.debug(f"新闻联播正文抓取失败 {item['url']}: {e}")
                            content = ""
                        if content:
                            self.update_summary(conn, article_id, content)
                            stat["enriched"] += 1
                            enriched_today += 1
                            time.sleep(0.3)

                conn.commit()
                if progress:
                    progress("新闻联播", index, total)
                time.sleep(0.2)
        finally:
            client.close()
            conn.close()
        return stat

    def collect_wscn(
        self,
        queries: List[str],
        days: int,
        progress: ProgressFn = None,
    ) -> Dict:
        """按主题词检索华尔街见闻历史文章（含发布时间，可回补历史）。"""
        cutoff = datetime.now() - timedelta(days=max(int(days), 1))
        stat = {"source": "wscn", "fetched": 0, "inserted": 0, "failed_queries": 0}
        if not queries:
            return stat

        conn = self.connect()
        client = httpx.Client(timeout=25, headers=_HEADERS, follow_redirects=True)
        try:
            for index, query in enumerate(queries, start=1):
                try:
                    items = self._fetch_wscn(client, query)
                except Exception as e:
                    stat["failed_queries"] += 1
                    logger.warning(f"见闻搜索失败 [{query}]: {e}")
                    items = []
                for item in items:
                    published = _parse_dt(item.get("published_at"))
                    if published is None or published < cutoff:
                        continue
                    stat["fetched"] += 1
                    if self.save_article(
                        conn,
                        source="wscn",
                        title=item.get("title", ""),
                        summary=item.get("summary", ""),
                        url=item.get("url", ""),
                        published_at=published.strftime("%Y-%m-%d %H:%M:%S"),
                    ):
                        stat["inserted"] += 1
                conn.commit()
                if progress:
                    progress("见闻搜索", index, len(queries))
                time.sleep(1.2)
        finally:
            client.close()
            conn.close()
        return stat

    def collect_flash(self, progress: ProgressFn = None) -> Dict:
        """归档三源快讯（接口只返回最新数据，需每日执行）。"""
        from core.akshare_compat import ak_api

        stat = {"source": "flash", "fetched": 0, "inserted": 0, "failed_sources": 0}
        conn = self.connect()
        try:
            tasks = (
                ("财联社", lambda: self._parse_cls(ak_api("stock_info_global_cls")(symbol="全部"))),
                ("东方财富", lambda: self._parse_em(ak_api("stock_info_global_em")())),
                ("新浪", lambda: self._parse_sina(ak_api("stock_info_global_sina")())),
            )
            for index, (name, loader) in enumerate(tasks, start=1):
                try:
                    items = loader()
                except Exception as e:
                    stat["failed_sources"] += 1
                    logger.warning(f"{name}快讯抓取失败: {e}")
                    items = []
                for item in items:
                    stat["fetched"] += 1
                    if self.save_article(conn, **item):
                        stat["inserted"] += 1
                conn.commit()
                if progress:
                    progress("财经快讯", index, len(tasks))
        finally:
            conn.close()
        return stat

    def collect_gdelt(
        self,
        queries: Dict[str, str],
        days: int,
        progress: ProgressFn = None,
    ) -> Dict:
        """按主题抓取 GDELT 国际报道；限流严重时自动跳过，不影响其它源。"""
        stat = {"source": "gdelt", "fetched": 0, "inserted": 0, "skipped": 0}
        if not queries:
            return stat

        end = datetime.utcnow()
        start = end - timedelta(days=max(int(days), 1))
        conn = self.connect()
        client = httpx.Client(timeout=30, headers=_HEADERS, follow_redirects=True)
        try:
            for index, (topic_id, query) in enumerate(queries.items(), start=1):
                items = self._fetch_gdelt(client, query, start, end, stat)
                for item in items:
                    stat["fetched"] += 1
                    if self.save_article(
                        conn,
                        source="gdelt",
                        title=item["title"],
                        summary="",
                        url=item["url"],
                        published_at=item["published_at"],
                        lang=item.get("lang", "en"),
                        domain=item.get("domain", ""),
                        topic_hint=topic_id,
                    ):
                        stat["inserted"] += 1
                conn.commit()
                if progress:
                    progress("GDELT 国际报道", index, len(queries))
                time.sleep(6)
        finally:
            client.close()
            conn.close()
        return stat

    # ------------------------------------------------------------------ 单源解析

    def _fetch_cctv_day(self, client: httpx.Client, day: date) -> List[Dict]:
        url = _CCTV_DAY_URL.format(day=day.strftime("%Y%m%d"))
        response = client.get(url)
        response.raise_for_status()
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(response.text, "lxml")
        items: List[Dict] = []
        for li in soup.find_all("li"):
            link = li.find("a", title=True)
            if not link:
                continue
            title = _clean_text(link.get("title"))
            href = (link.get("href") or "").strip()
            if not title or not href:
                continue
            # 首个条目是整期节目本身，不是单条新闻
            if title.startswith("《新闻联播》"):
                continue
            title = re.sub(r"^\[视频\]\s*", "", title)
            items.append({"title": title, "url": href})
        return items

    def _fetch_cctv_content(self, client: httpx.Client, url: str) -> str:
        response = client.get(url)
        response.raise_for_status()
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(response.text, "lxml")
        node = soup.find("div", class_="cnt_bd") or soup.find("div", class_="content_area")
        if node is None:
            return ""
        text = _clean_text(node.get_text(" ", strip=True))
        return re.sub(r"^央视网消息\s*[（(]新闻联播[）)]\s*[：:]\s*", "", text)

    def _fetch_wscn(self, client: httpx.Client, query: str) -> List[Dict]:
        # 该接口不支持分页/排序参数（page、offset、sort 均被忽略），只能调大 limit 拿全量
        response = client.get(_WSCN_SEARCH_API, params={"query": query, "limit": 100})
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data") or {}
        items: List[Dict] = []
        for raw in data.get("items") or []:
            title = _clean_text(raw.get("title") or "")
            if not title:
                continue
            summary = _clean_text(raw.get("content_short") or raw.get("content") or "")
            uri = (raw.get("uri") or "").split("?")[0]
            stamp = raw.get("display_time")
            published = None
            if isinstance(stamp, (int, float)):
                try:
                    published = datetime.fromtimestamp(float(stamp))
                except (OSError, OverflowError, ValueError):
                    published = None
            items.append({
                "title": title,
                "summary": summary,
                "url": uri,
                "published_at": published,
            })
        return items

    def _parse_cls(self, df) -> List[Dict]:
        items: List[Dict] = []
        if df is None:
            return items
        for row in df.to_dict("records"):
            title = _clean_text(row.get("标题"))
            content = _clean_text(row.get("内容"))
            if not title:
                title = content[:60]
            published = _parse_dt(f"{row.get('发布日期', '')} {row.get('发布时间', '')}".strip())
            if not title or published is None:
                continue
            items.append({
                "source": "cls",
                "title": title,
                "summary": content,
                "url": _FLASH_CHANNEL_URL["cls"],
                "published_at": published.strftime("%Y-%m-%d %H:%M:%S"),
            })
        return items

    def _parse_em(self, df) -> List[Dict]:
        items: List[Dict] = []
        if df is None:
            return items
        for row in df.to_dict("records"):
            title = _clean_text(row.get("标题"))
            if not title:
                continue
            published = _parse_dt(row.get("发布时间"))
            if published is None:
                continue
            items.append({
                "source": "em",
                "title": title,
                "summary": _clean_text(row.get("摘要")),
                "url": (row.get("链接") or "").strip(),
                "published_at": published.strftime("%Y-%m-%d %H:%M:%S"),
            })
        return items

    def _parse_sina(self, df) -> List[Dict]:
        items: List[Dict] = []
        if df is None:
            return items
        for row in df.to_dict("records"):
            content = _clean_text(row.get("内容"))
            if not content:
                continue
            match = re.match(r"^【(.+?)】(.*)$", content)
            title = match.group(1).strip() if match else content[:60]
            published = _parse_dt(row.get("时间"))
            if not title or published is None:
                continue
            items.append({
                "source": "sina",
                "title": title,
                "summary": content,
                "url": _FLASH_CHANNEL_URL["sina"],
                "published_at": published.strftime("%Y-%m-%d %H:%M:%S"),
            })
        return items

    def _fetch_gdelt(
        self,
        client: httpx.Client,
        query: str,
        start: datetime,
        end: datetime,
        stat: Dict,
    ) -> List[Dict]:
        params = {
            "query": query,
            "mode": "artlist",
            "maxrecords": "75",
            "format": "json",
            "sort": "datedesc",
            "startdatetime": start.strftime("%Y%m%d%H%M%S"),
            "enddatetime": end.strftime("%Y%m%d%H%M%S"),
        }
        response = None
        for attempt in range(3):
            try:
                response = client.get(_GDELT_DOC_API, params=params)
            except Exception as e:
                logger.warning(f"GDELT 请求异常（第 {attempt + 1} 次）: {e}")
                time.sleep(8)
                continue
            if response.status_code == 200:
                break
            if response.status_code == 429:
                logger.warning(f"GDELT 限流（第 {attempt + 1} 次），退避后重试")
                time.sleep(10 * (attempt + 1))
                continue
            logger.warning(f"GDELT 返回 {response.status_code}，跳过该查询")
            break

        if response is None or response.status_code != 200 or not response.text.strip():
            stat["skipped"] += 1
            return []

        try:
            articles = response.json().get("articles") or []
        except ValueError:
            stat["skipped"] += 1
            return []

        items: List[Dict] = []
        for raw in articles:
            title = _clean_text(raw.get("title"))
            url = (raw.get("url") or "").strip()
            published = _parse_dt(raw.get("seendate"))
            if not title or not url or published is None:
                continue
            # GDELT 的 seendate 是 UTC，统一换算成北京时间再落库，避免影响交易日判定
            published = published + timedelta(hours=8)
            items.append({
                "title": title,
                "url": url,
                "published_at": published.strftime("%Y-%m-%d %H:%M:%S"),
                "lang": raw.get("language") or "en",
                "domain": raw.get("domain") or "",
            })
        return items

    # ------------------------------------------------------------------ 检索

    def iter_articles(self, days: int) -> List[sqlite3.Row]:
        """窗口内全部文章（含 topic_hint），供事件聚合使用。"""
        cutoff = (date.today() - timedelta(days=max(int(days), 1) - 1)).isoformat()
        conn = self.connect()
        try:
            return conn.execute(
                """
                SELECT id, source, title, summary, url, published_at, dedup_key, topic_hint
                FROM articles
                WHERE substr(published_at, 1, 10) >= ?
                ORDER BY published_at DESC
                """,
                (cutoff,),
            ).fetchall()
        finally:
            conn.close()

    def search_articles(self, query: str, days: int = 90, limit: int = 200) -> List[sqlite3.Row]:
        """FTS5 全文检索（中文 bigram，多词为 AND）。"""
        tokens = _segment(query).split()
        if not tokens:
            return []
        match = " ".join(f'"{token}"' for token in tokens)
        cutoff = (date.today() - timedelta(days=max(int(days), 1) - 1)).isoformat()
        conn = self.connect()
        try:
            return conn.execute(
                """
                SELECT a.id, a.source, a.title, a.summary, a.url, a.published_at
                FROM articles_fts
                JOIN articles a ON a.id = articles_fts.rowid
                WHERE articles_fts MATCH ? AND substr(a.published_at, 1, 10) >= ?
                ORDER BY a.published_at DESC
                LIMIT ?
                """,
                (match, cutoff, int(limit)),
            ).fetchall()
        finally:
            conn.close()


news_hub = NewsHub()
