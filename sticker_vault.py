# -*- coding: utf-8 -*-
"""
QQ 原生小黄脸词典 + 自成长群聊语义表情包库 (StickerVault)
=============================================================================
职责：
1. QQFaceRegistry: 加载内置高频 QQ 小黄脸别名表，并可选从本机 NapCat `napcat.mjs`
   提取完整官方 QQ 小黄脸 QSid ↔ 中文名映射，支持入站 `[QQ表情:xxx]` 翻译与
   出站 `[face:xxx]` -> Comp.Face(id) 渲染；
2. StickerVault: 轻量 SQLite (WAL) + 原图 SHA-256 去重仓库，静默收录群聊动画表情包
   (sub_type=1) 与商城表情 (mface)，后台异步调用 Google Gemini REST API
   （通过 `x-goog-api-key` 请求头鉴权、支持多 Key 轮换与 429 指数退避、每日收录上限）
   建语义索引，支持内存向量缓存 + 余弦相似度 + 关键词混合斗图检索。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import ipaddress
import json
import math
import os
import random
import re
import socket
import sqlite3
import struct
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple, Union
from urllib.parse import urljoin, urlparse

import aiohttp
from astrbot.api import logger

try:
    from astrbot.api.star import StarTools
except Exception:  # pragma: no cover - 兼容无 StarTools 的精简测试环境
    StarTools = None  # type: ignore[assignment]

PLUGIN_NAME = "astrbot_plugin_qq_poke_react"
MAX_REDIRECT_HOPS = 2
STREAM_CHUNK_SIZE = 65536
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_BACKOFF_STEPS: Tuple[float, ...] = (60.0, 120.0, 300.0)

# 高频口语别名 -> 官方 QQ Face QSid
COMMON_FACE_ALIASES: Dict[str, int] = {
    "狗头": 277,
    "doge": 277,
    "汪汪": 277,
    "斜眼笑": 178,
    "滑稽": 178,
    "笑哭": 182,
    "破涕为笑": 182,
    "捂脸": 264,
    "裂开": 265,
    "吃瓜": 271,
    "暗中观察": 272,
    "赞": 76,
    "点赞": 76,
    "强": 76,
    "弱": 77,
    "踩": 77,
    "微笑": 14,
    "呲牙": 13,
    "偷笑": 20,
    "可爱": 21,
    "撇嘴": 1,
    "流泪": 5,
    "大哭": 9,
    "尴尬": 10,
    "发怒": 11,
    "调皮": 12,
    "惊讶": 0,
    "难过": 15,
    "酷": 16,
    "吐": 19,
    "白眼": 22,
    "傲慢": 23,
    "困": 25,
    "惊恐": 26,
    "流汗": 27,
    "憨笑": 28,
    "疑问": 32,
    "嘘": 33,
    "晕": 34,
    "衰": 36,
    "敲打": 38,
    "再见": 39,
    "鼓掌": 99,
    "坏笑": 101,
    "委屈": 106,
    "快哭了": 107,
    "阴险": 108,
    "亲亲": 109,
    "可怜": 111,
    "抱拳": 118,
    "握手": 78,
    "胜利": 79,
    "耶": 79,
    "OK": 124,
    "ok": 124,
    "爱心": 66,
    "心碎": 67,
    "玫瑰": 63,
    "拥抱": 49,
    "抱抱": 49,
    "比心": 319,
    "泪奔": 173,
    "无奈": 174,
    "卖萌": 175,
    "小纠结": 176,
    "喷血": 177,
    "托腮": 181,
    "沧桑": 262,
    "敬礼": 263,
    "石化": 266,
    "叹气": 267,
    "让我看看": 269,
    "摸鱼": 285,
    "加油": 279,
    "必胜": 280,
    "庆祝": 144,
    "烟花": 137,
    "爆筋": 146,
    "棒棒糖": 147,
    "喝奶茶": 299,
    "摸头": 307,
    "贴贴": 342,
    "牛": 305,
    "666": 298,
    "点赞大": 364,
}


def resolve_vault_dir(configured_dir: Optional[Union[str, Path]] = None) -> Path:
    """
    解析表情包库存储目录（零硬编码个人绝对路径）：
    1. 显式传入 / 插件配置 `sticker_vault_dir`
    2. 环境变量 `STICKER_VAULT_DIR`
    3. AstrBot 官方插件数据目录 `StarTools.get_data_dir(PLUGIN_NAME) / "sticker_vault"`
    4. 回退插件同级 `data/sticker_vault`
    """
    if configured_dir is not None and str(configured_dir).strip():
        return Path(str(configured_dir).strip()).expanduser()
    env_dir = str(os.environ.get("STICKER_VAULT_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    if StarTools is not None:
        try:
            base = StarTools.get_data_dir(PLUGIN_NAME)
            if base:
                return Path(base) / "sticker_vault"
        except Exception:
            pass
    return Path(__file__).resolve().parent / "data" / "sticker_vault"


def _normalize_key_list(raw: Any) -> List[str]:
    out: List[str] = []
    if isinstance(raw, str):
        for part in re.split(r"[\s,;]+", raw.strip()):
            if part:
                out.append(part)
    elif isinstance(raw, (list, tuple, set)):
        for item in raw:
            s = str(item or "").strip()
            if s:
                out.append(s)
    return out


def _extract_google_keys_from_cfg(cfg: Any) -> List[str]:
    if not isinstance(cfg, dict):
        return []
    keys: List[str] = []
    for src in cfg.get("provider_sources") or []:
        if not isinstance(src, dict):
            continue
        if src.get("id") == "google_free" or src.get("provider") == "google":
            keys.extend(_normalize_key_list(src.get("key")))
    return keys


def load_google_api_keys(
    *,
    explicit_keys: Optional[Union[str, Sequence[str]]] = None,
    astrbot_config: Optional[Dict[str, Any]] = None,
    fallback_cfg_path: Optional[Path] = None,
) -> List[str]:
    """
    按优先级聚合去重 Google Gemini API Key 池（不硬编码任何密钥或个人绝对路径）：
    1. 显式传入（插件配置或测试注入）
    2. 环境变量 `GEMINI_API_KEY`
    3. 内存中的 AstrBot 全局配置 `context.get_config()` (`google_free` / `google`)
    4. 相对路径回退 `parents[2]/cmd_config.json`（仅在未显式传入 `astrbot_config` 时）
    """
    collected: List[str] = []
    if explicit_keys is not None:
        collected.extend(_normalize_key_list(explicit_keys))
    env_key = os.environ.get("GEMINI_API_KEY")
    if env_key:
        collected.extend(_normalize_key_list(env_key))
    if astrbot_config is not None:
        collected.extend(_extract_google_keys_from_cfg(astrbot_config))
    else:
        cfg_path = fallback_cfg_path
        if cfg_path is None:
            try:
                cfg_path = Path(__file__).resolve().parents[2] / "cmd_config.json"
            except IndexError:
                cfg_path = None
        if cfg_path is not None and cfg_path.is_file():
            try:
                cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                collected.extend(_extract_google_keys_from_cfg(cfg))
            except Exception:
                pass

    deduped: List[str] = []
    seen: set[str] = set()
    for k in collected:
        if k not in seen:
            seen.add(k)
            deduped.append(k)
    return deduped


class QQFaceRegistry:
    """双向官方 QQ 系统表情表（内置常用别名 + 可选从 NapCat napcat.mjs 读取全量表）。"""

    def __init__(self, napcat_mjs_path: Optional[Union[str, Path]] = None) -> None:
        self.id_to_name: Dict[int, str] = {}
        self.name_to_id: Dict[str, int] = {}
        resolved: Optional[Path] = None
        if napcat_mjs_path is not None and str(napcat_mjs_path).strip():
            resolved = Path(str(napcat_mjs_path).strip()).expanduser()
        else:
            env_mjs = str(os.environ.get("NAPCAT_MJS_PATH") or "").strip()
            if env_mjs:
                resolved = Path(env_mjs).expanduser()
        self._load(resolved)

    def _load(self, mjs_path: Optional[Path]) -> None:
        # 1. 先灌入高频口语别名
        for alias, fid in COMMON_FACE_ALIASES.items():
            self.name_to_id[alias.lower()] = fid
            if fid not in self.id_to_name:
                self.id_to_name[fid] = alias

        # 2. 若配置了本机 NapCat napcat.mjs 路径且文件存在，尝试提取完整官方 sysface 表
        if mjs_path is not None and mjs_path.is_file():
            try:
                txt = mjs_path.read_text(encoding="utf-8", errors="ignore")
                pairs = re.findall(r'QSid:\s*"(\d+)"[^\}]{0,120}?QDes:\s*"([^"]+)"', txt)
                if not pairs:
                    pairs = re.findall(r'"QSid":\s*"(\d+)"[^\}]{0,120}?"QDes":\s*"([^"]+)"', txt)
                for sid_str, qdes in pairs:
                    fid = int(sid_str)
                    clean = qdes.lstrip("/").strip()
                    if not clean:
                        continue
                    self.id_to_name[fid] = clean
                    self.name_to_id[clean.lower()] = fid
                logger.info(
                    f"[sticker_vault] 从 NapCat 加载官方 QQ 小黄脸表完成: {len(self.id_to_name)} 个"
                )
            except Exception as exc:
                logger.warning(f"[sticker_vault] 读取 NapCat 表情表失败，使用内置表: {exc}")

    def get_name(self, face_id: int | str) -> str:
        try:
            fid = int(face_id)
        except (TypeError, ValueError):
            return str(face_id)
        return self.id_to_name.get(fid, str(fid))

    def resolve_id(self, token: str) -> Optional[int]:
        raw = str(token or "").strip().lstrip("/")
        if not raw:
            return None
        if raw.isdigit():
            return int(raw)
        low = raw.lower()
        if low in self.name_to_id:
            return self.name_to_id[low]
        candidates = [(len(k), v) for k, v in self.name_to_id.items() if low in k or k in low]
        if candidates:
            candidates.sort(key=lambda x: x[0])
            return candidates[0][1]
        return None


def _pack_vec(vec: List[float]) -> bytes:
    return struct.pack(f"<{len(vec)}f", *vec)


def _unpack_vec(blob: bytes) -> List[float]:
    if not blob:
        return []
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def _cosine_sim(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / (na * nb)


def _detect_image_ext(data: bytes) -> Tuple[str, str]:
    """返回 (ext, mime_type)，无法识别返回 ('', '')。"""
    if len(data) < 12:
        return "", ""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png", "image/png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg", "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif", "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return "", ""


def _is_blocked_ip(ip_str: str) -> bool:
    """
    判定非回环目标 IP 是否命中 SSRF 拦截网段（私网 / 链路本地 / 云元数据 / 组播 / 保留地址）。
    注：本地回环 (127.0.0.1 / ::1) 由调用方在明确放行本机 NapCat 媒体地址时提前处理。
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if ip.is_loopback:
        return False
    return bool(
        ip.is_private
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


class StickerVault:
    """
    自成长 QQ 群聊表情包语义仓库：
    - 存储类型 1: `image`（原图/GIF/WebP 文件，发出时带 sub_type=1 作为真 QQ 表情包气泡）
    - 存储类型 2: `mface`（QQ 商城表情元数据 emoji_package_id/emoji_id/key/summary，可原样回发）
    - 标注与向量：异步调用 Gemini REST API（Header `x-goog-api-key` + 多 Key 429 退避 + 每日上限）
    - 检索优化：SQLite WAL 模式 + 内存向量缓存（写入/淘汰/使用严格同步）
    """

    def __init__(
        self,
        vault_dir: Optional[Union[str, Path]] = None,
        *,
        max_items: int = 500,
        max_file_mb: int = 8,
        vision_model: str = "gemini-3.1-flash-lite",
        embed_model: str = "gemini-embedding-001",
        api_key: Optional[str] = None,
        api_keys: Optional[Sequence[str]] = None,
        astrbot_config: Optional[Dict[str, Any]] = None,
        daily_ingest_limit: int = 80,
        session_factory: Optional[Callable[[], Any]] = None,
        dns_resolver: Optional[Callable[[str, int], List[str]]] = None,
    ) -> None:
        self.vault_dir = resolve_vault_dir(vault_dir)
        self.files_dir = self.vault_dir / "files"
        self.db_path = self.vault_dir / "vault.sqlite"
        self.max_items = max(20, int(max_items))
        self.max_file_bytes = max(1, int(max_file_mb)) * 1024 * 1024
        self.vision_model = vision_model
        self.embed_model = embed_model
        self.daily_ingest_limit = max(0, int(daily_ingest_limit))

        if api_keys is not None:
            self._api_keys: List[str] = _normalize_key_list(list(api_keys))
        elif api_key is not None:
            self._api_keys = _normalize_key_list(api_key)
        else:
            self._api_keys = load_google_api_keys(astrbot_config=astrbot_config)

        self._api_key = self._api_keys[0] if self._api_keys else ""
        # key -> (cooldown_until_monotonic, consecutive_429_count)
        self._key_cooldowns: Dict[str, Tuple[float, int]] = {}
        self._key_rr_idx: int = 0

        self._daily_date: str = ""
        self._daily_ingest_count: int = 0

        self._bg_sem = asyncio.Semaphore(2)
        self._inflight_hashes: set[str] = set()
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._session_factory = session_factory
        self._dns_resolver = dns_resolver
        self._vec_cache: Optional[Dict[str, Dict[str, Any]]] = None

        self._init_storage()

    # -----------------------------------------------------------------
    # SQLite 连接与生命周期管理
    # -----------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_storage(self) -> None:
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS stickers (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    file_path TEXT DEFAULT '',
                    mime_type TEXT DEFAULT '',
                    mface_json TEXT DEFAULT '',
                    summary TEXT DEFAULT '',
                    caption TEXT DEFAULT '',
                    tags TEXT DEFAULT '',
                    embedding BLOB,
                    source_group TEXT DEFAULT '',
                    use_count INTEGER DEFAULT 0,
                    last_used_at REAL DEFAULT 0,
                    created_at REAL NOT NULL
                )
                """
            )
            conn.commit()

    async def _get_http_session(self) -> Any:
        if self._session_factory is not None:
            if self._http_session is None or getattr(self._http_session, "closed", False):
                self._http_session = self._session_factory()
            return self._http_session
        if self._http_session is None or self._http_session.closed:
            timeout = aiohttp.ClientTimeout(total=20, connect=8)
            self._http_session = aiohttp.ClientSession(timeout=timeout)
        return self._http_session

    async def close(self) -> None:
        """关闭复用的 aiohttp.ClientSession 并释放缓存引用。"""
        sess = self._http_session
        self._http_session = None
        if sess is not None and not getattr(sess, "closed", False):
            try:
                await sess.close()
            except Exception as exc:
                logger.debug(f"[sticker_vault] 关闭 HTTP 会话异常: {exc}")

    # -----------------------------------------------------------------
    # 每日收录限额与多 Key 429 指数退避
    # -----------------------------------------------------------------

    def _check_daily_limit(self) -> bool:
        """返回 True 表示允许继续收录，False 表示今日额度已满。"""
        if self.daily_ingest_limit <= 0:
            return True
        today = time.strftime("%Y-%m-%d")
        if self._daily_date != today:
            self._daily_date = today
            self._daily_ingest_count = 0
        return self._daily_ingest_count < self.daily_ingest_limit

    def _record_daily_ingest(self) -> None:
        if self.daily_ingest_limit <= 0:
            return
        today = time.strftime("%Y-%m-%d")
        if self._daily_date != today:
            self._daily_date = today
            self._daily_ingest_count = 0
        self._daily_ingest_count += 1

    def _iter_available_keys(self) -> List[str]:
        """按轮询顺序返回当前未处于 429 冷却期的 API Key 列表。"""
        if not self._api_keys:
            return []
        now = time.monotonic()
        n = len(self._api_keys)
        start = self._key_rr_idx % n
        self._key_rr_idx = (self._key_rr_idx + 1) % n
        ordered = [self._api_keys[(start + i) % n] for i in range(n)]
        available: List[str] = []
        for k in ordered:
            cd_until, _ = self._key_cooldowns.get(k, (0.0, 0))
            if now >= cd_until:
                available.append(k)
        return available

    def _mark_key_429(self, key: str) -> float:
        _, prev_count = self._key_cooldowns.get(key, (0.0, 0))
        new_count = prev_count + 1
        step_idx = min(new_count - 1, len(_BACKOFF_STEPS) - 1)
        backoff = _BACKOFF_STEPS[step_idx]
        self._key_cooldowns[key] = (time.monotonic() + backoff, new_count)
        logger.warning(
            f"[sticker_vault] Gemini 触发 HTTP 429，当前 Key 进入 {int(backoff)}s 退避冷却 (第 {new_count} 次)"
        )
        return backoff

    def _mark_key_ok(self, key: str) -> None:
        if key in self._key_cooldowns:
            self._key_cooldowns[key] = (0.0, 0)

    # -----------------------------------------------------------------
    # 查询统计与容量淘汰（带缓存同步）
    # -----------------------------------------------------------------

    def count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM stickers").fetchone()
            return int(row[0]) if row else 0

    def sample_recent(self, limit: int = 8) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, kind, summary, caption, tags, use_count FROM stickers ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def _enforce_capacity(self, conn: sqlite3.Connection) -> List[str]:
        cnt = conn.execute("SELECT COUNT(*) FROM stickers").fetchone()[0]
        if cnt <= self.max_items:
            return []
        overflow = cnt - self.max_items
        victims = conn.execute(
            "SELECT id, file_path FROM stickers ORDER BY use_count ASC, created_at ASC LIMIT ?",
            (overflow,),
        ).fetchall()
        evicted_ids: List[str] = []
        for vid, fp in victims:
            conn.execute("DELETE FROM stickers WHERE id=?", (vid,))
            evicted_ids.append(str(vid))
            if fp:
                try:
                    Path(fp).unlink(missing_ok=True)
                except Exception:
                    pass
        return evicted_ids

    @staticmethod
    def _row_to_cache_entry(row: Dict[str, Any]) -> Dict[str, Any]:
        emb = row.get("embedding")
        vec = _unpack_vec(emb) if isinstance(emb, (bytes, bytearray)) else list(row.get("vec") or [])
        return {
            "id": row["id"],
            "kind": row["kind"],
            "file_path": row.get("file_path") or "",
            "mime_type": row.get("mime_type") or "",
            "mface_json": row.get("mface_json") or "",
            "summary": row.get("summary") or "",
            "caption": row.get("caption") or "",
            "tags": row.get("tags") or "",
            "vec": vec,
            "source_group": row.get("source_group") or "",
            "use_count": int(row.get("use_count") or 0),
            "last_used_at": float(row.get("last_used_at") or 0.0),
            "created_at": float(row.get("created_at") or 0.0),
        }

    def _sync_cache_upsert(self, entry: Dict[str, Any], evicted_ids: Iterable[str]) -> None:
        if self._vec_cache is None:
            return
        for vid in evicted_ids:
            self._vec_cache.pop(vid, None)
        self._vec_cache[entry["id"]] = entry

    async def _ensure_vec_cache(self) -> Dict[str, Dict[str, Any]]:
        if self._vec_cache is not None:
            return self._vec_cache

        def _load_all() -> Dict[str, Dict[str, Any]]:
            with self._connect() as conn:
                conn.row_factory = sqlite3.Row
                rows = conn.execute("SELECT * FROM stickers").fetchall()
                return {str(r["id"]): self._row_to_cache_entry(dict(r)) for r in rows}

        self._vec_cache = await asyncio.to_thread(_load_all)
        return self._vec_cache

    # -----------------------------------------------------------------
    # Gemini REST API（Header x-goog-api-key + 多 Key 429 退避）
    # -----------------------------------------------------------------

    async def _post_gemini_json(
        self,
        url: str,
        payload: Dict[str, Any],
        timeout_seconds: float,
    ) -> Optional[Dict[str, Any]]:
        keys = self._iter_available_keys()
        if not keys:
            return None
        sess = await self._get_http_session()
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        for key in keys:
            headers = {
                "x-goog-api-key": key,
                "Content-Type": "application/json",
            }
            try:
                async with sess.post(url, json=payload, headers=headers, timeout=timeout) as resp:
                    if resp.status == 200:
                        self._mark_key_ok(key)
                        return await resp.json()
                    if resp.status == 429:
                        self._mark_key_429(key)
                        continue
                    logger.debug(f"[sticker_vault] Gemini 请求返回 HTTP {resp.status}")
                    return None
            except Exception as exc:
                logger.debug(f"[sticker_vault] Gemini 请求异常: {exc}")
                return None
        return None

    async def _gemini_caption_image(self, data: bytes, mime_type: str, hint: str = "") -> Tuple[str, str]:
        """用 Gemini 识图生成极简中文情绪/梗描述与逗号标签。"""
        if not self._api_keys:
            return hint or "表情包", hint or "表情包"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.vision_model}:generateContent"
        )
        prompt = (
            "你正在为 QQ 聊天表情包库建立检索索引。请用极简中文总结这张表情包，返回严格 JSON："
            '{"caption":"一句话描述画面、图中文字和核心情绪/梗(<=28字)","tags":"5个以内逗号分隔的情绪与场景检索词(如:震惊,无语,猫猫,嘲讽,吃瓜)"}。'
            + (f" 附带参考名：{hint}" if hint else "")
        )
        send_bytes = data
        send_mime = mime_type
        if mime_type == "image/gif":
            try:
                import io
                from PIL import Image as PILImage

                with PILImage.open(io.BytesIO(data)) as im:
                    im.seek(0)
                    buf = io.BytesIO()
                    im.convert("RGBA").save(buf, format="PNG")
                    send_bytes = buf.getvalue()
                    send_mime = "image/png"
            except Exception:
                pass

        payload = {
            "contents": [
                {
                    "parts": [
                        {"text": prompt},
                        {
                            "inline_data": {
                                "mime_type": send_mime,
                                "data": base64.b64encode(send_bytes).decode("ascii"),
                            }
                        },
                    ]
                }
            ],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
        }
        try:
            j = await self._post_gemini_json(url, payload, timeout_seconds=18)
            if not j:
                return hint or "表情包", hint or "表情包"
            txt = (
                j.get("candidates", [{}])[0]
                .get("content", {})
                .get("parts", [{}])[0]
                .get("text", "")
            )
            parsed = json.loads(txt)
            cap = str(parsed.get("caption") or hint or "表情包").strip()[:80]
            tags = str(parsed.get("tags") or cap).strip()[:120]
            return cap, tags
        except Exception as exc:
            logger.debug(f"[sticker_vault] Gemini 识图打标跳过: {exc}")
            return hint or "表情包", hint or "表情包"

    async def _gemini_embed(self, text: str) -> List[float]:
        """用 gemini-embedding-001 生成 768 维语义向量。"""
        if not self._api_keys or not text.strip():
            return []
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.embed_model}:embedContent"
        )
        payload = {
            "model": f"models/{self.embed_model}",
            "content": {"parts": [{"text": text.strip()[:400]}]},
            "outputDimensionality": 768,
        }
        try:
            j = await self._post_gemini_json(url, payload, timeout_seconds=12)
            if not j:
                return []
            vals = (j.get("embedding") or {}).get("values") or []
            return [float(x) for x in vals]
        except Exception as exc:
            logger.debug(f"[sticker_vault] Gemini 向量化跳过: {exc}")
            return []

    # -----------------------------------------------------------------
    # SSRF 防护与流式图片下载
    # -----------------------------------------------------------------

    async def _resolve_host_ips(self, host: str, port: int) -> List[str]:
        if self._dns_resolver is not None:
            res = self._dns_resolver(host, port)
            if asyncio.iscoroutine(res):
                return list(await res)
            return list(res)

        def _lookup() -> List[str]:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            ips: List[str] = []
            for info in infos:
                sockaddr = info[4]
                if sockaddr and sockaddr[0] not in ips:
                    ips.append(str(sockaddr[0]))
            return ips

        return await asyncio.to_thread(_lookup)

    async def _validate_download_url(self, url: str) -> Tuple[bool, str]:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            return False, "仅允许 http/https 图片地址"
        host = (parsed.hostname or "").strip().lower()
        if not host:
            return False, "无效图片主机名"

        # 显式放行本机 NapCat 回环媒体地址
        if host in ("localhost", "127.0.0.1", "::1"):
            return True, ""

        # 直接 IP 字面量校验
        try:
            ip_obj = ipaddress.ip_address(host)
            if ip_obj.is_loopback:
                return True, ""
            if _is_blocked_ip(host):
                return False, "拒绝访问内网或云元数据地址"
            return True, ""
        except ValueError:
            pass

        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            ips = await self._resolve_host_ips(host, port)
        except Exception:
            return False, "图片域名解析失败"
        if not ips:
            return False, "图片域名未解析到有效地址"
        for ip_str in ips:
            if _is_blocked_ip(ip_str):
                return False, "拒绝访问解析至内网或云元数据的地址"
        return True, ""

    # -----------------------------------------------------------------
    # 入库与检索
    # -----------------------------------------------------------------

    def _sticker_exists_sync(self, sid: str) -> bool:
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM stickers WHERE id=?", (sid,)).fetchone() is not None

    async def ingest_image_bytes(
        self,
        data: bytes,
        *,
        summary: str = "",
        source_group: str = "",
        caption_override: str = "",
        tags_override: str = "",
    ) -> Tuple[bool, str]:
        """入库一张表情包字节（先 SHA-256 去重，再每日限额与异步识图打标/向量化）。"""
        if not data or len(data) > self.max_file_bytes:
            return False, "图片为空或超过单张大小限制"
        ext, mime = _detect_image_ext(data)
        if not ext:
            return False, "非有效图片格式"

        digest = hashlib.sha256(data).hexdigest()[:24]
        sid = f"img_{digest}"
        if sid in self._inflight_hashes:
            return False, "正在入库去重"

        exists = await asyncio.to_thread(self._sticker_exists_sync, sid)
        if exists:
            return False, "已存在相同表情包"

        if not self._check_daily_limit():
            return False, f"今日自动收录已达上限 ({self.daily_ingest_limit})"

        self._inflight_hashes.add(sid)
        try:
            async with self._bg_sem:
                fp = self.files_dir / f"{sid}{ext}"
                await asyncio.to_thread(fp.write_bytes, data)

                clean_summary = summary.strip("[] ").strip()
                if clean_summary in ("动画表情", "图片", "表情"):
                    clean_summary = ""
                if caption_override:
                    cap = caption_override.strip()
                    tags = tags_override.strip() or cap
                else:
                    cap, tags = await self._gemini_caption_image(data, mime, hint=clean_summary)

                embed_text = f"{cap} {tags} {clean_summary}".strip()
                vec = await self._gemini_embed(embed_text)
                vec_blob = _pack_vec(vec) if vec else None
                created_at = time.time()

                def _save() -> List[str]:
                    with self._connect() as conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO stickers
                            (id, kind, file_path, mime_type, summary, caption, tags, embedding, source_group, created_at)
                            VALUES (?, 'image', ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (sid, str(fp), mime, clean_summary, cap, tags, vec_blob, source_group, created_at),
                        )
                        evicted = self._enforce_capacity(conn)
                        conn.commit()
                        return evicted

                evicted_ids = await asyncio.to_thread(_save)
                self._record_daily_ingest()
                self._sync_cache_upsert(
                    {
                        "id": sid,
                        "kind": "image",
                        "file_path": str(fp),
                        "mime_type": mime,
                        "mface_json": "",
                        "summary": clean_summary,
                        "caption": cap,
                        "tags": tags,
                        "vec": vec,
                        "source_group": source_group,
                        "use_count": 0,
                        "last_used_at": 0.0,
                        "created_at": created_at,
                    },
                    evicted_ids,
                )
                logger.info(f"[sticker_vault] 新收录表情包 {sid}: {cap} | tags={tags}")
                return True, f"已收录: {cap} ({tags})"
        finally:
            self._inflight_hashes.discard(sid)

    async def ingest_image_url(
        self,
        url: str,
        *,
        summary: str = "",
        source_group: str = "",
    ) -> Tuple[bool, str]:
        if not url or not url.startswith(("http://", "https://")):
            return False, "无效图片 URL"
        try:
            sess = await self._get_http_session()
            timeout = aiohttp.ClientTimeout(total=15)
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"}

            current_url = url
            for hop in range(MAX_REDIRECT_HOPS + 1):
                ok_url, reason = await self._validate_download_url(current_url)
                if not ok_url:
                    return False, f"SSRF 拦截: {reason}"

                async with sess.get(
                    current_url,
                    headers=headers,
                    timeout=timeout,
                    allow_redirects=False,
                ) as resp:
                    if resp.status in _REDIRECT_STATUSES:
                        loc = resp.headers.get("Location") or resp.headers.get("location")
                        if not loc:
                            return False, f"重定向缺少 Location (HTTP {resp.status})"
                        if hop >= MAX_REDIRECT_HOPS:
                            return False, "重定向次数超过安全上限"
                        current_url = urljoin(current_url, loc)
                        continue

                    if resp.status != 200:
                        return False, f"下载失败 HTTP {resp.status}"

                    cl_header = resp.headers.get("Content-Length") or resp.headers.get("content-length")
                    if cl_header:
                        try:
                            if int(cl_header) > self.max_file_bytes:
                                return False, "图片超过单张大小限制"
                        except ValueError:
                            pass

                    buf = bytearray()
                    async for chunk in resp.content.iter_chunked(STREAM_CHUNK_SIZE):
                        buf.extend(chunk)
                        if len(buf) > self.max_file_bytes:
                            return False, "图片超过单张大小限制"
                    data = bytes(buf)
                    return await self.ingest_image_bytes(
                        data, summary=summary, source_group=source_group
                    )

            return False, "重定向次数超过安全上限"
        except Exception as exc:
            return False, f"下载异常: {exc}"

    async def ingest_mface(
        self,
        mface_data: Dict[str, Any],
        *,
        source_group: str = "",
    ) -> Tuple[bool, str]:
        """收录 QQ 商城表情（保存完整 mface 元数据，可直接原样回发）。"""
        eid = str(mface_data.get("emoji_id") or "").strip()
        pkg = mface_data.get("emoji_package_id")
        key = str(mface_data.get("key") or "").strip()
        summary = str(mface_data.get("summary") or "").strip("[] ").strip()
        if not eid or pkg is None or not key:
            return False, "商城表情元数据不完整"

        sid = f"mface_{pkg}_{eid}"
        exists = await asyncio.to_thread(self._sticker_exists_sync, sid)
        if exists:
            return False, "已存在相同商城表情"

        if not self._check_daily_limit():
            return False, f"今日自动收录已达上限 ({self.daily_ingest_limit})"

        label = summary or f"商城表情{eid}"
        vec = await self._gemini_embed(f"QQ商城表情 {label}")
        vec_blob = _pack_vec(vec) if vec else None
        payload_json = json.dumps(
            {
                "emoji_id": eid,
                "emoji_package_id": int(pkg) if str(pkg).isdigit() else pkg,
                "key": key,
                "summary": f"[{label}]",
            },
            ensure_ascii=False,
        )
        created_at = time.time()

        def _save() -> List[str]:
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO stickers
                    (id, kind, mface_json, summary, caption, tags, embedding, source_group, created_at)
                    VALUES (?, 'mface', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, payload_json, label, label, label, vec_blob, source_group, created_at),
                )
                evicted = self._enforce_capacity(conn)
                conn.commit()
                return evicted

        evicted_ids = await asyncio.to_thread(_save)
        self._record_daily_ingest()
        self._sync_cache_upsert(
            {
                "id": sid,
                "kind": "mface",
                "file_path": "",
                "mime_type": "",
                "mface_json": payload_json,
                "summary": label,
                "caption": label,
                "tags": label,
                "vec": vec,
                "source_group": source_group,
                "use_count": 0,
                "last_used_at": 0.0,
                "created_at": created_at,
            },
            evicted_ids,
        )
        logger.info(f"[sticker_vault] 新收录商城表情 {sid}: {label}")
        return True, f"已收录商城表情: {label}"

    async def search(self, query: str, top_k: int = 3) -> List[Dict[str, Any]]:
        """语义向量（内存缓存）+ 关键词混合检索，返回最契合语境的表情包候选。"""
        q = str(query or "").strip()
        if not q:
            return []

        cache = await self._ensure_vec_cache()
        if not cache:
            return []

        q_vec = await self._gemini_embed(q)
        q_tokens = [t for t in re.split(r"[\s,，、/]+", q.lower()) if t]

        scored: List[Tuple[float, Dict[str, Any]]] = []
        stale_ids: List[str] = []
        now = time.time()

        for sid, row in list(cache.items()):
            if row["kind"] == "image" and (not row["file_path"] or not Path(row["file_path"]).exists()):
                stale_ids.append(sid)
                continue

            hay = f"{row.get('caption', '')} {row.get('tags', '')} {row.get('summary', '')}".lower()
            kw_score = 0.0
            if q.lower() in hay:
                kw_score += 0.45
            else:
                for tok in q_tokens:
                    if tok in hay:
                        kw_score += 0.25
                if kw_score == 0.0 and len(q) >= 2:
                    bigrams = [q[i : i + 2].lower() for i in range(len(q) - 1)]
                    hits = sum(1 for bg in bigrams if bg in hay)
                    kw_score += min(0.35, 0.12 * hits)

            vec_score = 0.0
            row_vec = row.get("vec")
            if q_vec and row_vec:
                vec_score = _cosine_sim(q_vec, row_vec)

            recency_penalty = 0.08 if (now - float(row.get("last_used_at") or 0)) < 600 else 0.0
            total = (vec_score * 0.72 + kw_score * 0.45 if q_vec else kw_score) - recency_penalty
            scored.append((total, row))

        for sid in stale_ids:
            cache.pop(sid, None)

        scored.sort(key=lambda x: x[0], reverse=True)
        out: List[Dict[str, Any]] = []
        for score, row in scored[: max(1, top_k)]:
            item = {k: v for k, v in row.items() if k != "vec"}
            item["score"] = round(score, 4)
            out.append(item)
        return out

    async def pick_best(self, query: str) -> Optional[Dict[str, Any]]:
        """选出最契合的一张（Top-2 得分相近时轻度随机防复读），并更新使用计数。"""
        cands = await self.search(query, top_k=3)
        if not cands:
            return None
        chosen = cands[0]
        if len(cands) >= 2 and (cands[0]["score"] - cands[1]["score"]) <= 0.04:
            chosen = random.choice(cands[:2])

        used_at = time.time()

        def _touch() -> None:
            with self._connect() as conn:
                conn.execute(
                    "UPDATE stickers SET use_count = use_count + 1, last_used_at = ? WHERE id = ?",
                    (used_at, chosen["id"]),
                )
                conn.commit()

        await asyncio.to_thread(_touch)
        if self._vec_cache is not None and chosen["id"] in self._vec_cache:
            self._vec_cache[chosen["id"]]["use_count"] += 1
            self._vec_cache[chosen["id"]]["last_used_at"] = used_at
        return chosen
