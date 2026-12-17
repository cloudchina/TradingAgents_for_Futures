#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""新闻事件服务

职责：
1. 读取 config/event_variety_map.yaml（主题 → 关键词 → 品种 → 阶段判定词）
2. 编排 modules.news_hub 的多源采集，并把文章按主题归类
3. 以「主题 + 日期」聚合成事件节点，标注阶段（升级 / 缓和 / 中性）
4. 提供事件检索（按品种、关键词、主题、时间窗）与统计
5. 后台刷新任务 + 进度（供前端轮询）

设计说明：
- P0 只做规则归类，不调用 LLM；事件标题取当日该主题最重要的一条新闻；
- 事件是「派生数据」，每次刷新在窗口内先删后建，避免累积脏数据；
- 采集与聚合分离，采集失败不影响已有事件可查。
"""
from __future__ import annotations

import json
import re
import statistics
import threading
import time
import uuid
from collections import defaultdict
from datetime import date, datetime, time as dt_time, timedelta
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import yaml
from loguru import logger

from modules.news_hub import NewsHub, news_hub
from services.trade_calendar import trade_calendar

_CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "event_variety_map.yaml"

# 事件标题优先取权威度高的来源
_SOURCE_RANK = {"cctv": 0, "wscn": 1, "gdelt": 2, "cls": 3, "em": 4, "sina": 5}

# 阶段中文标签（接口同时返回枚举与中文，方便前端直接展示）
_STAGE_LABEL = {"escalate": "升级", "ease": "缓和", "neutral": "中性"}

# 弱关键词判定所需的商品语境（避免「制裁」「去产能」在无关新闻里误命中）
_GENERIC_CONTEXT = ["期货", "大宗商品", "现货", "盘面", "主力合约"]
_commodity_terms_cache: Optional[List[str]] = None
_symbol_names_cache: Optional[Dict[str, str]] = None


def _symbol_names() -> Dict[str, str]:
    """品种代码 → 中文名（事件卡片展示用），首次调用后缓存。"""
    global _symbol_names_cache
    if _symbol_names_cache is not None:
        return _symbol_names_cache
    try:
        from services.commodity_service import commodity_service

        _symbol_names_cache = {
            str(item.get("symbol", "")).upper(): str(item.get("name") or "")
            for item in commodity_service.get_all_commodities()
            if item.get("symbol")
        }
    except Exception as e:
        logger.warning(f"加载品种名失败: {e}")
        _symbol_names_cache = {}
    return _symbol_names_cache


def _load_points(raw) -> List[str]:
    """事件要点在库里存 JSON 字符串，读取时还原为列表。"""
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    return [str(item) for item in data] if isinstance(data, list) else []


def _parse_json_object(text: str) -> Dict:
    """从模型回复里提取 JSON 对象（兼容 ```json 代码块与前后说明文字）。"""
    text = (text or "").strip()
    text = re.sub(r"^```[a-zA-Z]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return {}
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return {}
    return data if isinstance(data, dict) else {}


# 「中东」会命中「中东部（地区）」「中东欧」这类地理/天气词，命中时需排除
_KEYWORD_GUARDS = {"中东": ("中东部", "中东欧")}


def _contains(text: str, keyword: str) -> bool:
    """关键词命中判断，支持排除被更长词包含的误命中。"""
    guards = _KEYWORD_GUARDS.get(keyword)
    if not guards:
        return keyword in text
    start = 0
    while True:
        index = text.find(keyword, start)
        if index < 0:
            return False
        if not any(text.startswith(guard, index) for guard in guards):
            return True
        start = index + 1


def _commodity_terms() -> List[str]:
    """品种中文名（用于弱关键词的商品语境判断），首次调用后缓存。"""
    global _commodity_terms_cache
    if _commodity_terms_cache is not None:
        return _commodity_terms_cache
    try:
        from services.commodity_service import commodity_service

        terms = set()
        for item in commodity_service.get_all_commodities():
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            terms.add(name)
            short = name.replace("沪", "").replace("郑", "").replace("连", "")
            if short and short != name:
                terms.add(short)
        _commodity_terms_cache = sorted(terms)
    except Exception as e:
        logger.warning(f"加载品种名失败，弱关键词仅用通用商品语境: {e}")
        _commodity_terms_cache = []
    return _commodity_terms_cache


def _has_commodity_context(text: str) -> bool:
    if any(word in text for word in _GENERIC_CONTEXT):
        return True
    return any(name in text for name in _commodity_terms())



def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _row_get(row, key: str, default=""):
    try:
        value = row[key]
    except (IndexError, KeyError):
        return default
    return default if value is None else value


class EventService:
    """事件主题归类 + 事件聚合 + 检索"""

    def __init__(self, hub: Optional[NewsHub] = None) -> None:
        self.hub = hub or news_hub
        self._topics: List[dict] = []
        self._impact_config: Dict = {}
        self._topics_mtime: float = 0.0
        self._topics_lock = threading.Lock()
        self._lock = threading.Lock()
        self._tasks: Dict[str, dict] = {}
        self._active: Optional[str] = None

    # ------------------------------------------------------------------ 配置

    def topics(self) -> List[dict]:
        """加载主题配置；文件变更后自动重载，便于直接改 YAML 调试。"""
        with self._topics_lock:
            mtime = _CONFIG_PATH.stat().st_mtime if _CONFIG_PATH.exists() else 0.0
            if self._topics and mtime == self._topics_mtime:
                return self._topics
            if not _CONFIG_PATH.exists():
                logger.error(f"事件主题配置不存在: {_CONFIG_PATH}")
                self._topics = []
                self._topics_mtime = mtime
                return self._topics
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            self._impact_config = data.get("impact") or {}
            groups = data.get("variety_groups") or {}
            default_rules = data.get("default_stage_rules") or {}
            topics = []
            for raw in data.get("topics") or []:
                if not raw.get("id"):
                    continue
                # 品种组展开 + 去重，主题只维护组名，避免重复配置
                varieties: List[dict] = []
                seen_symbols = set()
                for group_name in raw.get("variety_groups") or []:
                    for item in groups.get(str(group_name)) or []:
                        symbol = str(item.get("symbol", "")).upper()
                        if symbol and symbol not in seen_symbols:
                            seen_symbols.add(symbol)
                            varieties.append(item)
                for item in raw.get("varieties") or []:
                    symbol = str(item.get("symbol", "")).upper()
                    if symbol and symbol not in seen_symbols:
                        seen_symbols.add(symbol)
                        varieties.append(item)
                topics.append({
                    "id": str(raw["id"]),
                    "name": str(raw.get("name") or raw["id"]),
                    "keywords": [str(k) for k in (raw.get("keywords") or []) if str(k).strip()],
                    "context_keywords": [
                        str(k) for k in (raw.get("context_keywords") or []) if str(k).strip()
                    ],
                    "search_queries": [str(q) for q in (raw.get("search_queries") or []) if str(q).strip()],
                    "gdelt_query": str(raw.get("gdelt_query") or "").strip(),
                    "varieties": varieties,
                    "stage_rules": {**default_rules, **(raw.get("stage_rules") or {})},
                    "overseas": bool(raw.get("overseas")),
                })
            self._topics = topics
            self._topics_mtime = mtime
            logger.info(f"事件主题配置已加载: {len(topics)} 个主题")
            return self._topics

    def impact_settings(self) -> Dict:
        """强度分档配置（config/event_variety_map.yaml 的 impact 段）。"""
        self.topics()
        cfg = self._impact_config or {}
        levels = []
        for item in cfg.get("levels") or []:
            try:
                levels.append((float(item["move"]), int(item["level"])))
            except (KeyError, TypeError, ValueError):
                continue
        levels.sort(key=lambda pair: pair[0], reverse=True)
        keywords = [
            str(item).strip()
            for item in (cfg.get("overseas_keywords") or [])
            if str(item).strip()
        ]
        return {
            "window": int(cfg.get("window") or 5),
            "domestic_days": max(1, int(cfg.get("domestic_days") or 1)),
            "overseas_days": max(1, int(cfg.get("overseas_days") or 2)),
            "intraday_threshold": float(cfg.get("intraday_threshold") or 5.0),
            "aggregation": str(cfg.get("aggregation") or "max").lower(),
            "pin_level": max(1, int(cfg.get("pin_level") or 4)),
            "pin_limit": max(1, int(cfg.get("pin_limit") or 10)),
            "pin_days": max(0, int(cfg.get("pin_days") if cfg.get("pin_days") is not None else 365)),
            "levels": levels or [(5.0, 5), (3.0, 4), (2.0, 3), (1.0, 2)],
            "overseas_keywords": keywords,
        }

    @staticmethod
    def _level(move: float, levels) -> int:
        for threshold, level in levels:
            if move >= threshold:
                return level
        return 1

    # 商品日盘 15:00 收盘；收盘后发布的新闻顺延到下一交易日
    MARKET_CLOSE = dt_time(15, 0)

    @staticmethod
    def _is_after_close(first_published_at, lead_source: str = "") -> bool:
        """发布时间是否晚于日盘收盘。

        15:00 前（含开盘前 08:00、盘中）发布 → 当日盘面即可反应；
        15:00 后（含夜盘、晚间）发布 → 顺延到下一交易日。
        无精确时间时按来源兜底：新闻联播 19:00 播出，按收盘后处理。
        """
        text = str(first_published_at or "").strip()
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                return datetime.strptime(text, fmt).time() > EventService.MARKET_CLOSE
            except ValueError:
                continue
        return lead_source == "cctv"

    def _topic_by_query(self, query: str) -> Optional[str]:
        """查询词命中主题名 / 主题 id / 主题关键词时，直接按主题过滤。"""
        query = (query or "").strip()
        if not query:
            return None
        for topic in self.topics():
            if query == topic["id"] or query == topic["name"]:
                return topic["id"]
            if query in topic["name"] or any(query in kw or kw in query for kw in topic["keywords"]):
                return topic["id"]
        return None

    # ------------------------------------------------------------------ 归类

    def match_topics(self, row) -> List[str]:
        """文章 → 主题。

        归属规则（按精度优先）：
        1. 采集时写入的 topic_hint（GDELT 用英文检索式采集，无法靠中文关键词匹配）；
        2. 强关键词命中；
        3. 弱关键词命中且文中存在商品语境（期货/现货/品种名等），
           避免「制裁」「去产能」这类泛化词把俄乌、OPEC 等无关新闻带进来。
        """
        hint = _row_get(row, "topic_hint", "")
        text = f"{_row_get(row, 'title')} {_row_get(row, 'summary')}"
        matched: List[str] = []
        for topic in self.topics():
            if hint and topic["id"] == hint:
                matched.append(topic["id"])
                continue
            if any(_contains(text, kw) for kw in topic["keywords"]):
                matched.append(topic["id"])
                continue
            weak = topic.get("context_keywords") or []
            if weak and any(_contains(text, kw) for kw in weak) and _has_commodity_context(text):
                matched.append(topic["id"])
        return matched

    @staticmethod
    def _relevance(row, keywords: List[str]) -> int:
        text = f"{_row_get(row, 'title')} {_row_get(row, 'summary')}"
        return sum(1 for kw in keywords if _contains(text, kw))

    @staticmethod
    def _dedupe(items) -> List:
        """同一标题可能被财联社/东财/新浪各发一条，事件层只保留来源最权威的一条，
        原始归档仍保留全部副本以便溯源。"""
        best: Dict[str, object] = {}
        for row in items:
            key = str(_row_get(row, "dedup_key")) or str(_row_get(row, "title"))
            current = best.get(key)
            rank = _SOURCE_RANK.get(str(_row_get(row, "source")), 9)
            if current is None or rank < _SOURCE_RANK.get(str(_row_get(current, "source")), 9):
                best[key] = row
        return list(best.values())

    @staticmethod
    def _stage(text: str, rules: dict) -> str:
        escalate = sum(text.count(k) for k in rules.get("escalate") or [])
        ease = sum(text.count(k) for k in rules.get("ease") or [])
        if escalate > ease:
            return "escalate"
        if ease > escalate:
            return "ease"
        return "neutral"

    @staticmethod
    def _rule_strength(article_count: int, sources) -> int:
        """事件强度（1-5）：以去重后的报道篇数为主，多来源交叉印证再加一档。"""
        if article_count >= 10:
            level = 5
        elif article_count >= 6:
            level = 4
        elif article_count >= 3:
            level = 3
        elif article_count >= 2:
            level = 2
        else:
            level = 1
        if len(sources) >= 3 and level < 5:
            level += 1
        return level

    def rebuild_events(self, days: int = 90) -> Dict:
        """重建窗口内的事件节点与品种关联。

        设计：
        - 事件按 (topic_id, event_date) 做 upsert，id 保持稳定，
          已生成的摘要与价格影响指标不会被日常刷新冲掉；
        - 窗口内不再命中的事件连同品种映射、影响记录一并清理；
        - article_topics 在窗口内先删后建，保证主题归类始终跟随最新规则。
        """
        self.hub.init_db()
        topics = {t["id"]: t for t in self.topics()}
        impact_cfg = self.impact_settings()
        cutoff = (date.today() - timedelta(days=max(int(days), 1) - 1)).isoformat()
        rows = self.hub.iter_articles(days)

        groups: Dict[Tuple[str, str], List] = defaultdict(list)
        conn = self.hub.connect()
        try:
            conn.execute(
                "DELETE FROM article_topics WHERE article_id IN "
                "(SELECT id FROM articles WHERE substr(published_at, 1, 10) >= ?)",
                (cutoff,),
            )

            for row in rows:
                day = str(_row_get(row, "published_at"))[:10]
                for topic_id in self.match_topics(row):
                    conn.execute(
                        "INSERT OR IGNORE INTO article_topics(article_id, topic_id) VALUES (?, ?)",
                        (row["id"], topic_id),
                    )
                    groups[(topic_id, day)].append(row)

            kept_ids: List[int] = []
            for (topic_id, day), items in groups.items():
                topic = topics.get(topic_id)
                if topic is None:
                    continue
                items = self._dedupe(items)
                text = " ".join(
                    f"{_row_get(r, 'title')} {_row_get(r, 'summary')}" for r in items
                )
                stage = self._stage(text, topic.get("stage_rules") or {})
                # 事件标题取「主题相关度最高 → 来源更权威 → 时间更新」的一条
                lead = max(
                    items,
                    key=lambda r: (
                        self._relevance(r, topic["keywords"]),
                        -_SOURCE_RANK.get(str(_row_get(r, "source")), 9),
                        str(_row_get(r, "published_at")),
                    ),
                )
                title = str(_row_get(lead, "title"))[:100]
                # 事件最早发布时间：决定影响从哪个交易日开始（15:00 后收盘→下一交易日）
                first_published = min(str(_row_get(r, "published_at")) for r in items)
                rule_strength = self._rule_strength(
                    len(items), {str(_row_get(r, "source")) for r in items}
                )
                lead_source = str(_row_get(lead, "source"))
                # 事件来源：海外事件存在时差，冲击窗口放宽到 2 个交易日
                overseas = (
                    bool(topic.get("overseas"))
                    or lead_source == "gdelt"
                    or any(kw in text for kw in impact_cfg["overseas_keywords"])
                )
                origin = "overseas" if overseas else "domestic"
                strength_days = (
                    impact_cfg["overseas_days"] if overseas else impact_cfg["domestic_days"]
                )
                conn.execute(
                    """
                    INSERT INTO events(topic_id, topic_name, event_date, title, stage,
                                       article_count, lead_url, lead_source,
                                       first_published_at, strength,
                                       strength_rule, strength_days, origin, move_pct,
                                       impact_date, impact_window, summary, key_points,
                                       summary_source, updated_at, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 0, '', 5,
                            '', '', 'rule', ?, ?)
                    ON CONFLICT(topic_id, event_date) DO UPDATE SET
                        topic_name = excluded.topic_name,
                        title = excluded.title,
                        stage = excluded.stage,
                        article_count = excluded.article_count,
                        lead_url = excluded.lead_url,
                        lead_source = excluded.lead_source,
                        first_published_at = excluded.first_published_at,
                        strength_rule = excluded.strength_rule,
                        strength_days = excluded.strength_days,
                        origin = excluded.origin,
                        updated_at = excluded.updated_at
                    """,
                    (topic_id, topic["name"], day, title, stage,
                     len(items), str(_row_get(lead, "url")), lead_source,
                     first_published, rule_strength, strength_days, origin,
                     _now(), _now()),
                )
                event_id = int(conn.execute(
                    "SELECT id FROM events WHERE topic_id = ? AND event_date = ?",
                    (topic_id, day),
                ).fetchone()["id"])
                kept_ids.append(event_id)
                # 品种映射跟随配置变化，整组重建
                conn.execute("DELETE FROM event_variety WHERE event_id = ?", (event_id,))
                for variety in topic.get("varieties") or []:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO event_variety
                            (event_id, symbol, channel, direction, lag_days)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            event_id,
                            str(variety["symbol"]).upper(),
                            str(variety.get("channel") or ""),
                            str(variety.get("direction") or "both"),
                            int(variety.get("lag_days") or 0),
                        ),
                    )

            # 清理窗口内已不再命中的事件（含品种映射与影响记录）
            if kept_ids:
                placeholders = ",".join("?" * len(kept_ids))
                stale = conn.execute(
                    f"SELECT id FROM events WHERE event_date >= ? AND id NOT IN ({placeholders})",
                    (cutoff, *kept_ids),
                ).fetchall()
            else:
                stale = conn.execute(
                    "SELECT id FROM events WHERE event_date >= ?", (cutoff,)
                ).fetchall()
            for row in stale:
                conn.execute("DELETE FROM event_variety WHERE event_id = ?", (row["id"],))
                conn.execute("DELETE FROM event_impact WHERE event_id = ?", (row["id"],))
                conn.execute("DELETE FROM events WHERE id = ?", (row["id"],))
            conn.commit()
            created = len(kept_ids)
        finally:
            conn.close()

        logger.info(
            f"事件聚合完成: {len(rows)} 篇文章 → {created} 个事件节点"
            f"（近 {days} 天，清理 {len(stale)} 个）"
        )
        return {"articles_scanned": len(rows), "events": created, "days": days}

    # ------------------------------------------------------------------ 事件摘要

    @staticmethod
    def _event_articles(conn, topic_id: str, day: str, limit: int = 6) -> List[dict]:
        """取某事件节点对应的新闻（跨源按标题去重），供摘要抽取使用。"""
        rows = conn.execute(
            """
            SELECT a.title, a.summary, a.source
            FROM article_topics at
            JOIN articles a ON a.id = at.article_id
            WHERE at.topic_id = ? AND substr(a.published_at, 1, 10) = ?
            ORDER BY a.published_at DESC
            """,
            (topic_id, day),
        ).fetchall()
        seen, items = set(), []
        for row in rows:
            key = str(row["title"])[:40]
            if key in seen:
                continue
            seen.add(key)
            items.append({
                "title": row["title"],
                "summary": row["summary"],
                "source": row["source"],
            })
            if len(items) >= limit:
                break
        return items

    @staticmethod
    def _llm_extract_event(event, articles: List[dict]) -> Optional[Dict]:
        """调用 LLM 生成事件摘要、关键要点与强度；失败返回 None（保留规则结果）。"""
        from agents.llm_client import llm_client

        lines = []
        for index, article in enumerate(articles, start=1):
            snippet = str(article.get("summary") or "")[:180]
            suffix = f"（{snippet}）" if snippet else ""
            lines.append(f"{index}. {article['title']}{suffix}")

        prompt = (
            "你是商品期货研究员。下面是同一主题、同一天的多条新闻，"
            "请提炼事件要点并判断其强度。\n"
            f"主题：{event['topic_name']}\n"
            f"日期：{event['event_date']}\n"
            "新闻：\n" + "\n".join(lines) + "\n\n"
            "只输出 JSON，不要任何解释：\n"
            '{"summary": "120字以内：发生了什么、影响哪些品种、方向（利多/利空/中性）",\n'
            ' "strength": 1到5的整数（1=个别媒体消息，3=多家媒体确认的行业事件，'
            '5=国家级政策或军事冲突）,\n'
            ' "key_points": ["最多3条关键事实，每条30字以内"]}'
        )

        response = llm_client.client.chat.completions.create(
            model=llm_client.resolve_model(None),
            messages=[{"role": "user", "content": prompt}],
            temperature=0.2,
            max_tokens=500,
            timeout=45,
        )
        data = _parse_json_object(response.choices[0].message.content or "")
        summary = str(data.get("summary") or "").strip()[:200]
        if not summary:
            return None

        try:
            strength = int(data.get("strength"))
        except (TypeError, ValueError):
            strength = 0
        if not 1 <= strength <= 5:
            strength = 0

        points = [
            str(point).strip()[:60]
            for point in (data.get("key_points") or [])
            if str(point).strip()
        ][:3]
        return {"summary": summary, "strength": strength, "key_points": points}

    def enrich_events(
        self,
        days: int = 90,
        limit: int = 30,
        refresh: bool = False,
        progress=None,
    ) -> Dict:
        """为事件节点生成 LLM 摘要与关键要点（逐条提交，任务中断不丢已生成结果）。"""
        self.hub.init_db()
        days = max(1, min(int(days), 3650))
        limit = max(1, min(int(limit), 200))
        cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
        condition = "event_date >= ?" + ("" if refresh else " AND summary = ''")

        conn = self.hub.connect()
        updated = failed = 0
        first_error = ""
        try:
            rows = conn.execute(
                f"SELECT id, topic_id, topic_name, event_date, title, strength "
                f"FROM events WHERE {condition} ORDER BY event_date DESC LIMIT ?",
                (cutoff, limit),
            ).fetchall()
            total = len(rows)
            for index, row in enumerate(rows, start=1):
                articles = self._event_articles(conn, row["topic_id"], row["event_date"])
                result = None
                if articles:
                    try:
                        result = self._llm_extract_event(row, articles)
                    except Exception as e:
                        failed += 1
                        if not first_error:
                            first_error = str(e)[:160]
                        logger.warning(
                            f"事件摘要生成失败 {row['topic_id']}/{row['event_date']}: {e}"
                        )
                if result:
                    conn.execute(
                        "UPDATE events SET summary = ?, key_points = ?, "
                        "summary_source = 'llm', strength = ?, updated_at = ? WHERE id = ?",
                        (
                            result["summary"],
                            json.dumps(result["key_points"], ensure_ascii=False),
                            result["strength"] or row["strength"],
                            _now(),
                            row["id"],
                        ),
                    )
                    conn.commit()
                    updated += 1
                if progress:
                    progress("生成事件摘要", index, total)
        finally:
            conn.close()

        logger.info(f"事件摘要完成: 处理 {updated + failed} 条，成功 {updated}，失败 {failed}")
        return {
            "total": updated + failed,
            "updated": updated,
            "failed": failed,
            "error": first_error,
            "days": days,
        }

    # ------------------------------------------------------------------ 价格影响

    def compute_impacts(
        self,
        days: int = 365,
        window: Optional[int] = None,
        refresh: bool = False,
        progress=None,
    ) -> Dict:
        """按「事件后品种实际波动」计算强度与窗口表现。

        - 强度分档与聚合方式由 config/event_variety_map.yaml 的 impact 段决定；
          默认任一映射品种窗口波动 ≥5% 即最高档；
        - 未来数据不足的事件标记 incomplete，强度保持 0（前端显示「待观察」），
          后续刷新会再次计算；
        - 新闻联播 19:00 播出，当日盘面未反应，因此从次一交易日起算。
        """
        from modules.event_study import event_study

        self.hub.init_db()
        days = max(1, min(int(days), 3650))
        settings = self.impact_settings()
        window = max(1, min(int(window or settings["window"]), 20))
        aggregation = settings["aggregation"]
        levels = settings["levels"]
        cutoff = (date.today() - timedelta(days=days - 1)).isoformat()

        conn = self.hub.connect()
        processed = measured = incomplete = skipped = 0
        try:
            condition = "event_date >= ?" + ("" if refresh else " AND move_pct = 0")
            events = conn.execute(
                f"SELECT id, topic_id, event_date, lead_source, first_published_at, "
                f"strength_days, intraday_move_pct, intraday_date, intraday_symbol "
                f"FROM events WHERE {condition} ORDER BY event_date DESC",
                (cutoff,),
            ).fetchall()
            total = len(events)
            topics = {t["id"]: t for t in self.topics()}

            for index, event in enumerate(events, start=1):
                topic = topics.get(event["topic_id"])
                if topic is None:
                    skipped += 1
                    continue

                # 影响起始交易日：15:00 收盘前（含开盘前/盘中）发布算当日，收盘后顺延到下一交易日
                strict_next = self._is_after_close(
                    event["first_published_at"], str(event["lead_source"])
                )
                reaction_days = max(1, int(event["strength_days"] or 1))
                conn.execute("DELETE FROM event_impact WHERE event_id = ?", (event["id"],))
                complete_moves: List[Tuple[float, int, str]] = []
                entry_date = ""

                for order, variety in enumerate(topic.get("varieties") or []):
                    symbol = str(variety["symbol"]).upper()
                    result = event_study.measure(
                        symbol,
                        event["event_date"],
                        window=window,
                        direction=str(variety.get("direction") or "both"),
                        strict_next=strict_next,
                        reaction_days=reaction_days,
                    )
                    if not result:
                        continue
                    measured += 1
                    if result["status"] == "incomplete":
                        incomplete += 1
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO event_impact
                            (event_id, symbol, entry_date, status, ret_1d,
                             max_abs_ret, cum_ret, reaction_days, reaction_move,
                             vol_before, vol_after, vol_ratio,
                             direction, direction_hit, window, computed_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            event["id"],
                            result["symbol"],
                            result["entry_date"],
                            result["status"],
                            result["ret_1d"],
                            result["max_abs_ret"],
                            result["cum_ret"],
                            reaction_days,
                            result["reaction_move"],
                            result["vol_before"],
                            result["vol_after"],
                            result["vol_ratio"],
                            result["direction"],
                            result["direction_hit"],
                            result["window"],
                            _now(),
                        ),
                    )
                    if result["reaction_complete"]:
                        # 强度口径：事件后 1 个交易日（海外 2 个）的最大单日波动
                        complete_moves.append(
                            (result["reaction_move"], order, result["symbol"])
                        )
                    if not entry_date:
                        entry_date = result["entry_date"]

                has_complete = bool(complete_moves)
                intraday_move = float(event["intraday_move_pct"] or 0)
                intraday_date = str(event["intraday_date"] or "")
                driver = ""
                if has_complete:
                    if aggregation == "median":
                        move_value = statistics.median(
                            [m for m, _, _ in complete_moves]
                        )
                    else:
                        # 动态核心：以配置首位品种为初始值，其它品种波动更大时自动替换
                        driver_move, _, driver = max(
                            complete_moves, key=lambda item: (item[0], -item[1])
                        )
                        move_value = driver_move
                    # 盘中已触发过更大波动时，以盘中幅度为准（收盘回吐不应降低强度）
                    mode = "close"
                    if intraday_date and intraday_date == entry_date and intraday_move / 100 > move_value:
                        move_value = intraday_move / 100
                        mode = "intraday"
                        driver = str(event["intraday_symbol"] or driver)
                    strength = self._level(move_value * 100, levels)
                    new_move_pct = round(move_value * 100, 2)
                else:
                    # 长窗口数据未齐：保留盘中告警结果，避免把已提升的强度清零
                    move_value = intraday_move / 100 if intraday_move else 0.0
                    strength = self._level(intraday_move, levels) if intraday_move else 0
                    mode = "intraday" if intraday_move else "close"
                    driver = str(event["intraday_symbol"] or "") if intraday_move else ""
                    new_move_pct = round(intraday_move, 2)
                    entry_date = intraday_date or entry_date

                # 旧提醒未记录盘中驱动品种时，从提醒表回填
                if not driver and mode == "intraday" and intraday_date:
                    alert = conn.execute(
                        "SELECT symbol FROM event_alerts WHERE event_id = ? "
                        "AND alert_date = ? ORDER BY id DESC LIMIT 1",
                        (event["id"], intraday_date),
                    ).fetchone()
                    if alert:
                        driver = str(alert["symbol"] or "")

                conn.execute(
                    "UPDATE events SET move_pct = ?, strength = ?, strength_mode = ?, "
                    "driver_symbol = ?, impact_date = ?, impact_window = ?, "
                    "updated_at = ? WHERE id = ?",
                    (
                        new_move_pct,
                        strength,
                        mode,
                        driver,
                        entry_date,
                        window,
                        _now(),
                        event["id"],
                    ),
                )
                conn.commit()
                processed += 1
                if progress:
                    progress("计算事件影响", index, total)
        finally:
            conn.close()

        logger.info(
            f"事件影响计算完成: 事件 {processed} 个，品种 {measured} 个"
            f"（未完成窗口 {incomplete}，跳过 {skipped}）"
        )
        return {
            "events": processed,
            "varieties": measured,
            "incomplete": incomplete,
            "skipped": skipped,
            "window": window,
            "days": days,
        }

    def impact_stats(self, days: int = 365, topic: Optional[str] = None) -> Dict:
        """同主题历史事件的分品种表现：平均波动、平均累计涨跌、方向命中率。"""
        days = max(1, min(int(days), 3650))
        cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
        where = ["e.event_date >= ?"]
        params: List = [cutoff]
        if topic:
            where.append("e.topic_id = ?")
            params.append(topic)

        conn = self.hub.connect()
        try:
            rows = conn.execute(
                f"""
                SELECT e.topic_id, e.topic_name, i.symbol, i.direction,
                       COUNT(*) AS samples,
                       AVG(i.reaction_move) AS avg_reaction,
                       AVG(i.max_abs_ret) AS avg_move,
                       AVG(i.cum_ret) AS avg_cum,
                       SUM(CASE WHEN i.direction_hit = 1 THEN 1 ELSE 0 END) AS hits,
                       SUM(CASE WHEN i.direction_hit IS NOT NULL THEN 1 ELSE 0 END) AS judged
                FROM event_impact i
                JOIN events e ON e.id = i.event_id
                WHERE {' AND '.join(where)} AND i.status = 'ok'
                GROUP BY e.topic_id, i.symbol
                ORDER BY e.topic_id, samples DESC
                """,
                tuple(params),
            ).fetchall()
        finally:
            conn.close()

        items = []
        for row in rows:
            judged = int(row["judged"] or 0)
            items.append({
                "topic_id": row["topic_id"],
                "topic_name": row["topic_name"],
                "symbol": row["symbol"],
                "name": self.symbol_name(row["symbol"]),
                "direction": row["direction"],
                "samples": row["samples"],
                "avg_reaction": round(float(row["avg_reaction"] or 0) * 100, 2),
                "avg_move": round(float(row["avg_move"] or 0) * 100, 2),
                "avg_cum": round(float(row["avg_cum"] or 0) * 100, 2),
                "judged": judged,
                "hit_rate": round(int(row["hits"] or 0) / judged, 2) if judged else None,
            })
        return {"days": days, "topic": topic, "count": len(items), "items": items}

    # ------------------------------------------------------------------ 盘中级

    @staticmethod
    def _in_session(now: datetime) -> bool:
        """是否处于可交易时段：日盘 09:00-15:00，夜盘 21:00-02:30。"""
        minutes = now.hour * 60 + now.minute
        return (9 * 60 <= minutes <= 15 * 60) or (
            minutes >= 21 * 60 or minutes <= 2 * 60 + 30
        )

    @staticmethod
    def _session_trading_date(now: datetime) -> Optional[str]:
        """当前行情所属交易日：夜盘归属下一交易日，日盘归属当日。"""
        today = now.date().isoformat()
        if now.hour >= 21:
            return trade_calendar.trading_days_after(today, 1) or today
        if now.hour < 3:
            return today if trade_calendar.is_trading_day(today) else (
                trade_calendar.trading_days_after(today, 1) or today
            )
        return today if trade_calendar.is_trading_day(today) else None

    @classmethod
    def _entry_trading_date(cls, event) -> str:
        """事件影响的起始交易日（与收盘后事件研究的口径一致）。"""
        event_date = str(_row_get(event, "event_date"))
        if cls._is_after_close(
            _row_get(event, "first_published_at"), str(_row_get(event, "lead_source"))
        ):
            return trade_calendar.trading_days_after(event_date, 1) or event_date
        if trade_calendar.is_trading_day(event_date):
            return event_date
        return trade_calendar.trading_days_after(event_date, 1) or event_date

    # 事件雷达默认只展示最近 5 个交易日；趋势仍在延续的老事件保留
    RECENT_TRADING_DAYS = 5
    TREND_RETAIN_PATTERNS = ("_1A", "_1B")  # 趋势关键位置：1a 加速 / 1b 平稳

    @classmethod
    def _recent_trading_cutoff(cls, days: int = RECENT_TRADING_DAYS) -> str:
        """最近 N 个交易日的起始日期（含当天，若当天是交易日）。"""
        cursor = date.today()
        remaining = max(1, int(days))
        while True:
            if trade_calendar.is_trading_day(cursor.isoformat()):
                remaining -= 1
            if remaining <= 0:
                return cursor.isoformat()
            cursor -= timedelta(days=1)

    @classmethod
    def _retained_events(
        cls, conn, before: str, since: str = "1970-01-01"
    ) -> Dict[int, str]:
        """老事件保留判定：核心品种当前处于趋势加速（1a）或平稳（1b）阶段。"""
        try:
            from services.position_service import position_service

            snapshot = position_service.get_snapshot() or {}
        except Exception as e:
            logger.warning(f"读取趋势关键位置快照失败，事件列表按交易日截断: {e}")
            return {}

        generated = str(snapshot.get("generated_at") or "")[:10]
        if generated:
            try:
                if (date.today() - date.fromisoformat(generated)).days > 10:
                    return {}
            except ValueError:
                pass

        items = {
            str(item.get("symbol") or "").upper(): item
            for item in (snapshot.get("items") or [])
        }
        if not items:
            return {}

        rows = conn.execute(
            """
            SELECT e.id, e.event_date, e.driver_symbol,
                   (SELECT symbol FROM event_variety WHERE event_id = e.id
                    ORDER BY rowid LIMIT 1) AS core_symbol
            FROM events e
            WHERE e.event_date < ? AND e.event_date >= ?
            """,
            (before, since),
        ).fetchall()

        retained: Dict[int, str] = {}
        for row in rows:
            symbol = str(row["driver_symbol"] or row["core_symbol"] or "").upper()
            item = items.get(symbol)
            if not item:
                continue
            code = str(item.get("position_code") or "")
            if any(pattern in code for pattern in cls.TREND_RETAIN_PATTERNS):
                retained[row["id"]] = (
                    f"{symbol} {item.get('position_name') or ''}".strip()
                )
        return retained

    def _pinned_events(self, before: str) -> Dict[int, str]:
        """强冲击老事件置顶：已滑出近 5 个交易日窗口的高强度事件。

        只置顶「老」事件：仍在近期窗口内的事件本来就按日期展示，无需重复提升；
        回看窗口由 pin_days 控制（0=不限），按强度、波动幅度筛选并限制条数，
        防止置顶区无限膨胀。
        """
        cfg = self.impact_settings()
        level = int(cfg["pin_level"])
        limit = int(cfg["pin_limit"])
        pin_days = int(cfg["pin_days"])
        since = (
            "1970-01-01"
            if pin_days <= 0
            else (date.today() - timedelta(days=pin_days - 1)).isoformat()
        )

        conn = self.hub.connect()
        try:
            rows = conn.execute(
                """
                SELECT id, strength, move_pct FROM events
                WHERE strength >= ? AND event_date >= ? AND event_date < ?
                ORDER BY strength DESC, COALESCE(move_pct, 0) DESC, event_date DESC
                LIMIT ?
                """,
                (level, since, before, limit),
            ).fetchall()
        finally:
            conn.close()

        pinned: Dict[int, str] = {}
        for row in rows:
            reason = f"强冲击 {row['strength']}/5"
            if row["move_pct"] is not None:
                reason += f" · 波动 {row['move_pct']}%"
            pinned[row["id"]] = reason
        return pinned

    @staticmethod
    def _fetch_intraday_quote(symbol: str) -> Optional[Dict]:
        """盘中报价：优先新浪主连，返回相对昨结的盘中最大偏离幅度。"""
        try:
            import akshare as ak

            frame = ak.futures_zh_spot(
                symbol=f"{symbol.upper()}0", market="CF", adjust="0"
            )
        except Exception as e:
            logger.debug(f"{symbol} 盘中报价获取失败: {e}")
            return None
        if frame is None or frame.empty:
            return None

        row = frame.iloc[0]

        def _num(key: str) -> float:
            try:
                return float(row.get(key) or 0)
            except (TypeError, ValueError):
                return 0.0

        prev = _num("last_settle_price") or _num("last_close")
        trade = _num("current_price")
        high = _num("high") or trade
        low = _num("low") or trade
        if prev <= 0 or trade <= 0:
            return None

        excursion = max(abs(high - prev), abs(low - prev), abs(trade - prev)) / prev
        return {
            "symbol": symbol.upper(),
            "prev": prev,
            "trade": trade,
            "move": excursion,
            "change": (trade - prev) / prev,
        }

    def check_intraday(
        self,
        threshold: Optional[float] = None,
        force: bool = False,
        dry_run: bool = False,
        progress=None,
    ) -> Dict:
        """盘中检查：未收盘但映射品种波动达到阈值时，提前提升事件强度并生成提醒。

        - 仅处理「影响起始交易日 = 当前交易日」的事件；
        - 幅度取盘中最高/最低/最新价相对昨结的最大偏离（即使收盘回吐也不会漏掉）；
        - 同一事件同一天只生成一条提醒（UNIQUE(event_id, alert_date)）。
        """
        cfg = self.impact_settings()
        threshold = float(
            threshold if threshold is not None else cfg["intraday_threshold"]
        )
        now = datetime.now()
        if not force and not self._in_session(now):
            return {"skipped": "非交易时段", "checked_at": _now()}
        session_date = self._session_trading_date(now)
        if not session_date:
            return {"skipped": "非交易日", "checked_at": _now()}

        cutoff = (date.today() - timedelta(days=7)).isoformat()
        conn = self.hub.connect()
        created = updated = 0
        try:
            events = conn.execute(
                """
                SELECT id, topic_id, topic_name, event_date, title, strength,
                       strength_days, first_published_at, lead_source, intraday_move_pct
                FROM events WHERE event_date >= ?
                """,
                (cutoff,),
            ).fetchall()
            targets = [
                event for event in events
                if self._entry_trading_date(event) == session_date
            ]
            if not targets:
                return {
                    "session_date": session_date,
                    "events": 0,
                    "alerts": 0,
                    "checked_at": _now(),
                }

            topics = {t["id"]: t for t in self.topics()}
            symbols = sorted({
                str(variety["symbol"]).upper()
                for event in targets
                for variety in (topics.get(event["topic_id"]) or {}).get("varieties", [])
            })
            quotes: Dict[str, Dict] = {}
            for index, symbol in enumerate(symbols, start=1):
                quote = self._fetch_intraday_quote(symbol)
                if quote:
                    quotes[symbol] = quote
                if progress:
                    progress("盘中行情", index, len(symbols))
                time.sleep(0.15)

            candidates = []
            for event in targets:
                topic = topics.get(event["topic_id"])
                if not topic:
                    continue
                best = None
                for variety in topic.get("varieties") or []:
                    symbol = str(variety["symbol"]).upper()
                    quote = quotes.get(symbol)
                    if not quote:
                        continue
                    if best is None or quote["move"] > best["move"]:
                        best = quote
                if not best:
                    continue
                move_pct = round(best["move"] * 100, 2)
                if move_pct < threshold:
                    continue

                level = self._level(move_pct, cfg["levels"])
                symbol_name = self.symbol_name(best["symbol"])
                title = str(event["title"])[:60]
                message = f"{best['symbol']} {symbol_name} 盘中波动 {move_pct}%（事件：{title}）"
                candidates.append({
                    "event_id": event["id"],
                    "date": session_date,
                    "symbol": best["symbol"],
                    "move_pct": move_pct,
                    "level": level,
                    "message": message,
                })
                if dry_run:
                    continue

                conn.execute(
                    """
                    UPDATE events SET strength = MAX(strength, ?),
                        strength_mode = 'intraday',
                        intraday_move_pct = MAX(intraday_move_pct, ?),
                        intraday_date = ?, intraday_symbol = ?, alerted_at = ?
                    WHERE id = ?
                    """,
                    (level, move_pct, session_date, best["symbol"], _now(), event["id"]),
                )
                cursor = conn.execute(
                    """
                    INSERT OR IGNORE INTO event_alerts
                        (event_id, alert_date, topic_id, topic_name, symbol,
                         symbol_name, move_pct, threshold, title, message, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event["id"], session_date, event["topic_id"],
                        event["topic_name"], best["symbol"], symbol_name,
                        move_pct, threshold, event["title"], message, _now(),
                    ),
                )
                if cursor.rowcount:
                    created += 1
                updated += 1
            if not dry_run:
                conn.commit()
        finally:
            conn.close()

        logger.info(
            f"盘中事件检查完成: 交易日 {session_date}，事件 {len(targets)} 个，"
            f"触发 {len(candidates)} 个，新增提醒 {created} 条"
        )
        return {
            "session_date": session_date,
            "events": len(targets),
            "triggered": len(candidates),
            "alerts": created,
            "updated": updated,
            "candidates": candidates if dry_run else [],
            "threshold": threshold,
            "checked_at": _now(),
        }

    # ------------------------------------------------------------------ 提醒

    def list_alerts(self, unread_only: bool = True, limit: int = 20) -> Dict:
        limit = max(1, min(int(limit), 100))
        conn = self.hub.connect()
        try:
            where = "WHERE read_at = ''" if unread_only else ""
            rows = conn.execute(
                f"""
                SELECT id, event_id, alert_date, topic_id, topic_name, symbol,
                       symbol_name, move_pct, threshold, title, message,
                       created_at, read_at
                FROM event_alerts {where}
                ORDER BY id DESC LIMIT ?
                """,
                (limit,),
            ).fetchall()
            unread = conn.execute(
                "SELECT COUNT(*) AS c FROM event_alerts WHERE read_at = ''"
            ).fetchone()["c"]
        finally:
            conn.close()
        return {
            "count": len(rows),
            "unread": unread,
            "alerts": [dict(row) for row in rows],
        }

    def mark_alerts_read(self, ids: Optional[List[int]] = None) -> Dict:
        conn = self.hub.connect()
        try:
            if ids:
                placeholders = ",".join("?" * len(ids))
                cursor = conn.execute(
                    f"UPDATE event_alerts SET read_at = ? WHERE id IN ({placeholders}) "
                    f"AND read_at = ''",
                    (_now(), *[int(i) for i in ids]),
                )
            else:
                cursor = conn.execute(
                    "UPDATE event_alerts SET read_at = ? WHERE read_at = ''", (_now(),)
                )
            conn.commit()
            return {"updated": cursor.rowcount}
        finally:
            conn.close()

    # ------------------------------------------------------------------ 刷新

    def refresh(
        self,
        days: int = 3,
        sources: Optional[Iterable[str]] = None,
        progress=None,
    ) -> Dict:
        """采集 + 聚合。单个数据源失败不影响其它源与已有数据。"""
        days = max(1, min(int(days), 3650))
        selected = set(sources or ("cctv", "wscn", "flash", "gdelt"))
        self.hub.init_db()
        topics = self.topics()
        stats: Dict[str, Dict] = {}

        enrich_keywords = sorted(
            {kw for t in topics for kw in t["keywords"] + t.get("context_keywords", [])}
        )
        wscn_queries: List[str] = []
        for topic in topics:
            for query in topic["search_queries"]:
                if query not in wscn_queries:
                    wscn_queries.append(query)
        gdelt_queries = {
            t["id"]: t["gdelt_query"] for t in topics if t.get("gdelt_query")
        }

        try:
            if "cctv" in selected:
                stats["cctv"] = self.hub.collect_cctv(days, progress, enrich_keywords)
            if "wscn" in selected:
                stats["wscn"] = self.hub.collect_wscn(wscn_queries, days, progress)
            if "flash" in selected:
                stats["flash"] = self.hub.collect_flash(progress)
            if "gdelt" in selected:
                stats["gdelt"] = self.hub.collect_gdelt(gdelt_queries, days, progress)
        finally:
            if progress:
                progress("聚合事件", 0, 1)
            stats["events"] = self.rebuild_events(days)
            if progress:
                progress("聚合事件", 1, 1)
            # 事件强度按价格反应计算；失败不阻塞采集结果落库
            try:
                stats["impacts"] = self.compute_impacts(days=days, progress=progress)
            except Exception as e:
                logger.warning(f"事件影响计算失败（不影响采集）: {e}")
                stats["impacts"] = {"events": 0, "error": str(e)[:160]}

        stats["inserted"] = sum(
            int(v.get("inserted", 0)) for v in stats.values() if isinstance(v, dict)
        )
        return stats

    # ------------------------------------------------------------------ 查询

    @staticmethod
    def symbol_name(symbol: str) -> str:
        return _symbol_names().get(str(symbol).upper(), "")

    def search_events(
        self,
        days: int = 90,
        symbol: Optional[str] = None,
        query: Optional[str] = None,
        topic: Optional[str] = None,
        limit: int = 50,
        recent_only: bool = True,
    ) -> Dict:
        """事件检索：按时间窗 + 品种 + 关键词 + 主题组合过滤，返回事件及来源链接。

        recent_only=True 时只展示最近 5 个交易日的事件；核心品种仍处于趋势加速（1a）
        或平稳（1b）阶段的老事件会继续保留，并标记 retained / retain_reason。
        """
        days = max(1, min(int(days), 3650))
        limit = max(1, min(int(limit), 200))
        cutoff = (date.today() - timedelta(days=days - 1)).isoformat()
        if recent_only:
            # 趋势延续保留需要回看全历史，不受时间窗限制
            cutoff = "1970-01-01"
        retain_map: Dict[int, str] = {}
        pin_map: Dict[int, str] = {}
        recent_cutoff: Optional[str] = None
        if recent_only:
            recent_cutoff = self._recent_trading_cutoff()
            conn = self.hub.connect()
            try:
                retain_map = self._retained_events(conn, recent_cutoff, cutoff)
            finally:
                conn.close()
            try:
                pin_map = self._pinned_events(recent_cutoff)
            except Exception as e:
                logger.warning(f"强冲击事件置顶计算失败（不影响列表）: {e}")

        where = ["event_date >= ?"]
        params: List = [cutoff]

        if recent_only:
            keep_ids = {**retain_map, **pin_map}
            if keep_ids:
                placeholders = ",".join("?" * len(keep_ids))
                where.append(f"(event_date >= ? OR id IN ({placeholders}))")
                params.extend([recent_cutoff, *keep_ids.keys()])
            else:
                where.append("event_date >= ?")
                params.append(recent_cutoff)

        if topic:
            where.append("topic_id = ?")
            params.append(topic)

        if query:
            matched_topic = self._topic_by_query(query)
            if matched_topic:
                if matched_topic != topic:
                    where.append("topic_id = ?")
                    params.append(matched_topic)
            else:
                articles = self.hub.search_articles(query, days=days, limit=500)
                pairs = self._article_topic_days(articles)
                if not pairs:
                    return {"days": days, "count": 0, "events": [], "query": query}
                clause = " OR ".join(["(topic_id = ? AND event_date = ?)"] * len(pairs))
                where.append(f"({clause})")
                for topic_id, day in pairs:
                    params.extend([topic_id, day])

        if symbol:
            where.append("id IN (SELECT event_id FROM event_variety WHERE symbol = ?)")
            params.append(symbol.upper())

        pinned_ids = list(pin_map.keys())
        order_sql = " ORDER BY event_date DESC, id DESC"
        if pinned_ids:
            marks = ",".join("?" * len(pinned_ids))
            order_sql = (
                f" ORDER BY CASE WHEN id IN ({marks}) THEN 0 ELSE 1 END, "
                f"CASE WHEN id IN ({marks}) THEN strength ELSE 0 END DESC, "
                "event_date DESC, id DESC"
            )
        sql = (
            "SELECT id, topic_id, topic_name, event_date, title, stage, "
            "article_count, lead_url, lead_source, first_published_at, "
            "strength, strength_rule, strength_days, driver_symbol, "
            "origin, move_pct, impact_date, impact_window, summary, key_points, "
            "summary_source, updated_at FROM events WHERE "
            + " AND ".join(where)
            + order_sql
            + " LIMIT ?"
        )
        if pinned_ids:
            # ORDER BY 中两处 IN 占位符各需要一份参数
            params.extend(pinned_ids)
            params.extend(pinned_ids)
        params.append(limit)

        conn = self.hub.connect()
        try:
            rows = conn.execute(sql, params).fetchall()
            events = []
            for row in rows:
                varieties = conn.execute(
                    "SELECT symbol, channel, direction, lag_days FROM event_variety "
                    "WHERE event_id = ? ORDER BY rowid",
                    (row["id"],),
                ).fetchall()
                articles = conn.execute(
                    """
                    SELECT a.title, a.url, a.source, a.published_at
                    FROM article_topics at
                    JOIN articles a ON a.id = at.article_id
                    WHERE at.topic_id = ? AND substr(a.published_at, 1, 10) = ?
                    ORDER BY a.published_at DESC
                    LIMIT 6
                    """,
                    (row["topic_id"], row["event_date"]),
                ).fetchall()
                top_articles: List[dict] = []
                seen_titles = set()
                for a in articles:
                    title_key = a["title"][:40]
                    if title_key in seen_titles:
                        continue
                    seen_titles.add(title_key)
                    top_articles.append({
                        "title": a["title"],
                        "url": a["url"],
                        "source": a["source"],
                        "published_at": a["published_at"],
                    })
                    if len(top_articles) >= 3:
                        break
                impacts = conn.execute(
                    """
                    SELECT symbol, entry_date, status, ret_1d, max_abs_ret, cum_ret,
                           reaction_days, reaction_move, vol_before, vol_after,
                           vol_ratio, direction, direction_hit, window
                    FROM event_impact WHERE event_id = ?
                    ORDER BY reaction_move DESC
                    """,
                    (row["id"],),
                ).fetchall()
                events.append({
                    "id": row["id"],
                    "topic_id": row["topic_id"],
                    "topic_name": row["topic_name"],
                    "date": row["event_date"],
                    "title": row["title"],
                    "stage": row["stage"],
                    "stage_label": _STAGE_LABEL.get(row["stage"], row["stage"]),
                    "article_count": row["article_count"],
                    "lead_url": row["lead_url"],
                    "lead_source": row["lead_source"],
                    "first_published_at": row["first_published_at"],
                    "strength": row["strength"],
                    "strength_rule": row["strength_rule"],
                    "strength_days": row["strength_days"],
                    "driver_symbol": row["driver_symbol"],
                    "driver_name": self.symbol_name(row["driver_symbol"])
                    if row["driver_symbol"] else "",
                    "origin": row["origin"],
                    "move_pct": row["move_pct"],
                    "impact_date": row["impact_date"],
                    "impact_window": row["impact_window"],
                    "summary": row["summary"],
                    "key_points": _load_points(row["key_points"]),
                    "summary_source": row["summary_source"],
                    "updated_at": row["updated_at"],
                    "retained": row["id"] in retain_map,
                    "retain_reason": retain_map.get(row["id"], ""),
                    "pinned": row["id"] in pin_map,
                    "pin_reason": pin_map.get(row["id"], ""),
                    "impacts": [
                        {
                            "symbol": i["symbol"],
                            "name": self.symbol_name(i["symbol"]),
                            "entry_date": i["entry_date"],
                            "status": i["status"],
                            "ret_1d": i["ret_1d"],
                            "max_abs_ret": i["max_abs_ret"],
                            "cum_ret": i["cum_ret"],
                            "reaction_days": i["reaction_days"],
                            "reaction_move": i["reaction_move"],
                            "vol_ratio": i["vol_ratio"],
                            "direction": i["direction"],
                            "direction_hit": i["direction_hit"],
                            "window": i["window"],
                            "driver": i["symbol"] == row["driver_symbol"],
                        }
                        for i in impacts
                    ],
                    "varieties": [
                        {
                            "symbol": v["symbol"],
                            "name": _symbol_names().get(v["symbol"], ""),
                            "channel": v["channel"],
                            "direction": v["direction"],
                            "lag_days": v["lag_days"],
                        }
                        for v in varieties
                    ],
                    "articles": top_articles,
                })
        finally:
            conn.close()

        return {
            "days": days,
            "recent_only": recent_only,
            "recent_cutoff": recent_cutoff,
            "retained_count": len(retain_map),
            "pinned_count": sum(1 for e in events if e["pinned"]),
            "symbol": symbol.upper() if symbol else None,
            "query": query,
            "count": len(events),
            "events": events,
        }

    def _article_topic_days(self, articles) -> List[Tuple[str, str]]:
        if not articles:
            return []
        ids = [int(a["id"]) for a in articles]
        placeholders = ",".join("?" * len(ids))
        conn = self.hub.connect()
        try:
            rows = conn.execute(
                f"""
                SELECT DISTINCT at.topic_id, substr(a.published_at, 1, 10) AS day
                FROM article_topics at
                JOIN articles a ON a.id = at.article_id
                WHERE at.article_id IN ({placeholders})
                """,
                ids,
            ).fetchall()
        finally:
            conn.close()
        return [(r["topic_id"], r["day"]) for r in rows][:200]

    def search_articles(self, query: str, days: int = 90, limit: int = 50) -> Dict:
        rows = self.hub.search_articles(query, days=days, limit=limit)
        return {
            "query": query,
            "days": days,
            "count": len(rows),
            "articles": [
                {
                    "title": r["title"],
                    "summary": r["summary"][:200],
                    "url": r["url"],
                    "source": r["source"],
                    "published_at": r["published_at"],
                }
                for r in rows
            ],
        }

    def stats(self) -> Dict:
        self.hub.init_db()
        conn = self.hub.connect()
        try:
            article_rows = conn.execute(
                "SELECT source, COUNT(*) AS c, MIN(published_at) AS first_at, "
                "MAX(published_at) AS last_at FROM articles GROUP BY source"
            ).fetchall()
            event_rows = conn.execute(
                "SELECT id, topic_id, topic_name, event_date FROM events"
            ).fetchall()
            total_articles = conn.execute("SELECT COUNT(*) AS c FROM articles").fetchone()["c"]
            # 与列表口径一致：近 5 个交易日 + 趋势延续保留
            recent_cutoff = self._recent_trading_cutoff()
            retain_map = self._retained_events(conn, recent_cutoff)
            visible_events = [
                row for row in event_rows
                if row["event_date"] >= recent_cutoff or row["id"] in retain_map
            ]
            by_topic: Dict[str, Dict] = {}
            for row in visible_events:
                bucket = by_topic.setdefault(
                    row["topic_id"], {"name": row["topic_name"], "events": 0}
                )
                bucket["events"] += 1
        finally:
            conn.close()
        return {
            "db": str(self.hub.db_path()),
            "articles": total_articles,
            "events": len(visible_events),
            "events_total": len(event_rows),
            "recent_cutoff": recent_cutoff,
            "retained_count": len(retain_map),
            "by_source": {
                r["source"]: {
                    "count": r["c"],
                    "first": r["first_at"],
                    "last": r["last_at"],
                }
                for r in article_rows
            },
            "by_topic": by_topic,
            "topics": [
                {
                    "id": t["id"],
                    "name": t["name"],
                    "keywords": t["keywords"],
                    "context_keywords": t.get("context_keywords") or [],
                    "varieties": [v["symbol"] for v in t["varieties"]],
                }
                for t in self.topics()
            ],
        }

    # ------------------------------------------------------------------ 任务

    def submit_refresh(
        self,
        days: int = 3,
        sources: Optional[List[str]] = None,
    ) -> Tuple[dict, bool]:
        """提交后台采集任务，返回 (task, already_running)。"""
        return self._submit(
            "refresh",
            days,
            lambda progress: self.refresh(days=days, sources=sources, progress=progress),
        )

    def submit_enrich(
        self,
        days: int = 90,
        limit: int = 30,
        refresh: bool = False,
    ) -> Tuple[dict, bool]:
        """提交后台摘要生成任务，返回 (task, already_running)。"""
        return self._submit(
            "enrich",
            days,
            lambda progress: self.enrich_events(
                days=days, limit=limit, refresh=refresh, progress=progress
            ),
        )

    def submit_impact(
        self,
        days: int = 365,
        window: Optional[int] = None,
        refresh: bool = False,
    ) -> Tuple[dict, bool]:
        """提交后台事件影响计算任务，返回 (task, already_running)。"""
        return self._submit(
            "impact",
            days,
            lambda progress: self.compute_impacts(
                days=days, window=window, refresh=refresh, progress=progress
            ),
        )

    def submit_intraday(self, force: bool = True) -> Tuple[dict, bool]:
        """提交后台盘中检查任务，返回 (task, already_running)。"""
        return self._submit(
            "intraday",
            0,
            lambda progress: self.check_intraday(force=force, progress=progress),
        )

    def _submit(self, kind: str, days: int, runner) -> Tuple[dict, bool]:
        with self._lock:
            active = self._tasks.get(self._active) if self._active else None
            if active and active["status"] in ("pending", "running"):
                return active, True
            task = {
                "task_id": uuid.uuid4().hex[:12],
                "kind": kind,
                "status": "pending",
                "created_at": _now(),
                "finished_at": None,
                "days": days,
                "progress": {"current": 0, "total": 0, "percent": 0, "message": "任务已提交"},
                "stats": None,
                "error": None,
            }
            self._tasks[task["task_id"]] = task
            self._active = task["task_id"]
            self._prune()

        threading.Thread(
            target=self._run_task,
            args=(task["task_id"], runner),
            daemon=True,
            name=f"news-{kind}-{task['task_id']}",
        ).start()
        return task, False

    def _run_task(self, task_id: str, runner) -> None:
        task = self._tasks[task_id]

        def progress(stage: str, done: int, total: int) -> None:
            task["progress"] = {
                "current": done,
                "total": total,
                "percent": int(done / total * 100) if total else 0,
                "message": stage,
            }

        task["status"] = "running"
        try:
            task["stats"] = runner(progress)
            task["status"] = "success"
        except Exception as e:
            task["status"] = "failed"
            task["error"] = str(e)[:300]
            logger.exception(f"新闻事件任务失败: {e}")
        finally:
            task["finished_at"] = _now()
            task["progress"] = {**task["progress"], "percent": 100, "message": "任务结束"}

    def get_task(self, task_id: str) -> Optional[dict]:
        return self._tasks.get(task_id)

    def _prune(self) -> None:
        if len(self._tasks) <= 20:
            return
        for key in sorted(self._tasks, key=lambda k: self._tasks[k]["created_at"])[:-20]:
            self._tasks.pop(key, None)


event_service = EventService()
