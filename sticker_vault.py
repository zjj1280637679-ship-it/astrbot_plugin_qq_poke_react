# -*- coding: utf-8 -*-
"""
QQ 原生小黄脸全量词典 + 自成长群聊语义表情包库
=============================================================================
职责：
1. QQFaceRegistry: 可选从本机 NapCat `napcat.mjs` 提取 329 个官方 QQ 小黄脸 QSid ↔ 中文名映射，
   叠加高频口语别名，支持入站 `[QQ表情:xxx]` 翻译与出站 `[face:xxx]` -> Comp.Face(id) 渲染；
2. StickerVault: 存储在插件数据目录（可通过环境变量 `STICKER_VAULT_DIR` 自定义）的轻量 SQLite + 原图去重仓库，静默收录群聊动画表情包 (sub_type=1)
   与商城表情 (mface)，后台异步调用免费 Google Gemini (`gemini-3.1-flash-lite` 识图打标签 +
   `gemini-embedding-001` 768 维向量) 建语义索引，支持余弦相似度 + 关键词混合斗图检索。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import os
import random
import re
import sqlite3
import struct
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from astrbot.api import logger

# 默认动态路径（支持环境变量覆盖，避免硬编码本机绝对路径）
_ASTRBOT_DATA_DIR = Path(__file__).resolve().parents[2]
DEFAULT_VAULT_DIR = Path(
    os.environ.get("STICKER_VAULT_DIR")
    or (_ASTRBOT_DATA_DIR / "plugin_data" / "astrbot_plugin_qq_poke_react" / "sticker_vault")
)
_env_napcat_mjs = os.environ.get("NAPCAT_MJS_PATH", "").strip()
DEFAULT_NAPCAT_MJS: Optional[Path] = Path(_env_napcat_mjs) if _env_napcat_mjs else None
DEFAULT_ASTRBOT_CFG = Path(
    os.environ.get("ASTRBOT_CMD_CONFIG") or (_ASTRBOT_DATA_DIR / "cmd_config.json")
)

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


class QQFaceRegistry:
    """双向官方 QQ 系统表情表（自动从 NapCat napcat.mjs 读取 329 条 + 常用别名）。"""

    def __init__(self, napcat_mjs_path: Optional[Path] = None) -> None:
        self.id_to_name: Dict[int, str] = {}
        self.name_to_id: Dict[str, int] = {}
        self._load(napcat_mjs_path or DEFAULT_NAPCAT_MJS)

    def _load(self, mjs_path: Optional[Path]) -> None:
        # 1. 先灌入高频口语别名
        for alias, fid in COMMON_FACE_ALIASES.items():
            self.name_to_id[alias.lower()] = fid
            if fid not in self.id_to_name:
                self.id_to_name[fid] = alias

        # 2. 尝试直接从本机 NapCat 提取完整官方 329 条 sysface
        if mjs_path and mjs_path.is_file():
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
        # 轻量模糊包含匹配（优先最短匹配）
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


def _load_google_free_api_key(cfg_path: Path = DEFAULT_ASTRBOT_CFG) -> str:
    """自动复用 AstrBot 已配置的 google_free API Key（不硬编码密钥）。"""
    try:
        if not cfg_path.exists():
            return ""
        cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        for src in cfg.get("provider_sources") or []:
            if src.get("id") == "google_free" or src.get("provider") == "google":
                keys = src.get("key") or []
                if isinstance(keys, list) and keys and str(keys[0]).strip():
                    return str(keys[0]).strip()
                if isinstance(keys, str) and keys.strip():
                    return keys.strip()
    except Exception:
        pass
    return ""


class StickerVault:
    """
    自成长 QQ 群聊表情包语义仓库（默认位于插件数据目录，可用 STICKER_VAULT_DIR 覆盖）：
    - 存储类型 1: `image`（原图/GIF/WebP 文件，发出时带 sub_type=1 作为真 QQ 表情包气泡）
    - 存储类型 2: `mface`（QQ 商城表情元数据 emoji_package_id/emoji_id/key/summary，可原样回发）
    - 标注与向量：异步调用免费 gemini-3.1-flash-lite（识图写中文梗标签）+ gemini-embedding-001（768 维向量）
    """

    def __init__(
        self,
        vault_dir: Optional[Path] = None,
        *,
        max_items: int = 500,
        max_file_mb: int = 8,
        vision_model: str = "gemini-3.1-flash-lite",
        embed_model: str = "gemini-embedding-001",
        api_key: Optional[str] = None,
    ) -> None:
        self.vault_dir = Path(vault_dir or DEFAULT_VAULT_DIR)
        self.files_dir = self.vault_dir / "files"
        self.db_path = self.vault_dir / "vault.sqlite"
        self.max_items = max(20, int(max_items))
        self.max_file_bytes = max(1, int(max_file_mb)) * 1024 * 1024
        self.vision_model = vision_model
        self.embed_model = embed_model
        self._api_key = api_key if api_key is not None else _load_google_free_api_key()
        self._bg_sem = asyncio.Semaphore(2)
        self._inflight_hashes: set[str] = set()
        self._init_storage()

    def _init_storage(self) -> None:
        self.vault_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as conn:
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

    def count(self) -> int:
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute("SELECT COUNT(*) FROM stickers").fetchone()
            return int(row[0]) if row else 0

    def sample_recent(self, limit: int = 8) -> List[Dict[str, Any]]:
        with sqlite3.connect(self.db_path) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT id, kind, summary, caption, tags, use_count FROM stickers ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [dict(r) for r in rows]

    def _enforce_capacity(self, conn: sqlite3.Connection) -> None:
        cnt = conn.execute("SELECT COUNT(*) FROM stickers").fetchone()[0]
        if cnt <= self.max_items:
            return
        overflow = cnt - self.max_items
        victims = conn.execute(
            "SELECT id, file_path FROM stickers ORDER BY use_count ASC, created_at ASC LIMIT ?",
            (overflow,),
        ).fetchall()
        for vid, fp in victims:
            conn.execute("DELETE FROM stickers WHERE id=?", (vid,))
            if fp:
                try:
                    Path(fp).unlink(missing_ok=True)
                except Exception:
                    pass

    async def _gemini_caption_image(self, data: bytes, mime_type: str, hint: str = "") -> Tuple[str, str]:
        """用免费 gemini-3.1-flash-lite 生成极简中文情绪/梗描述与逗号标签。"""
        if not self._api_key:
            return hint or "表情包", hint or "表情包"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.vision_model}:generateContent?key={self._api_key}"
        )
        prompt = (
            "你正在为 QQ 聊天表情包库建立检索索引。请用极简中文总结这张表情包，返回严格 JSON："
            '{"caption":"一句话描述画面、图中文字和核心情绪/梗(<=28字)","tags":"5个以内逗号分隔的情绪与场景检索词(如:震惊,无语,猫猫,嘲讽,吃瓜)"}。'
            + (f" 附带参考名：{hint}" if hint else "")
        )
        # GIF 首帧直接传 image/gif（Gemini 支持 png/jpeg/webp；若是 gif 尝试转首帧 png 以防报错）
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
            timeout = aiohttp.ClientTimeout(total=18)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.post(url, json=payload) as resp:
                    if resp.status != 200:
                        return hint or "表情包", hint or "表情包"
                    j = await resp.json()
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
        """用免费 gemini-embedding-001 生成 768 维语义向量。"""
        if not self._api_key or not text.strip():
            return []
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{self.embed_model}:embedContent?key={self._api_key}"
        )
        payload = {
            "model": f"models/{self.embed_model}",
            "content": {"parts": [{"text": text.strip()[:400]}]},
            "outputDimensionality": 768,
        }
        try:
            timeout = aiohttp.ClientTimeout(total=12)
            async with aiohttp.ClientSession(timeout=timeout) as sess:
                async with sess.post(url, json=payload) as resp:
                    if resp.status != 200:
                        return []
                    j = await resp.json()
                    vals = (j.get("embedding") or {}).get("values") or []
                    return [float(x) for x in vals]
        except Exception as exc:
            logger.debug(f"[sticker_vault] Gemini 向量化跳过: {exc}")
            return []

    async def ingest_image_bytes(
        self,
        data: bytes,
        *,
        summary: str = "",
        source_group: str = "",
        caption_override: str = "",
        tags_override: str = "",
    ) -> Tuple[bool, str]:
        """入库一张表情包字节（自动去重 + 异步识图打标与向量化）。"""
        if not data or len(data) > self.max_file_bytes:
            return False, "图片为空或超过单张大小限制"
        ext, mime = _detect_image_ext(data)
        if not ext:
            return False, "非有效图片格式"

        digest = hashlib.sha256(data).hexdigest()[:24]
        sid = f"img_{digest}"
        if sid in self._inflight_hashes:
            return False, "正在入库去重"

        with sqlite3.connect(self.db_path) as conn:
            exists = conn.execute("SELECT id FROM stickers WHERE id=?", (sid,)).fetchone()
            if exists:
                return False, "已存在相同表情包"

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

                def _save() -> None:
                    with sqlite3.connect(self.db_path) as conn:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO stickers
                            (id, kind, file_path, mime_type, summary, caption, tags, embedding, source_group, created_at)
                            VALUES (?, 'image', ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (sid, str(fp), mime, clean_summary, cap, tags, vec_blob, source_group, time.time()),
                        )
                        self._enforce_capacity(conn)
                        conn.commit()

                await asyncio.to_thread(_save)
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
            timeout = aiohttp.ClientTimeout(total=15)
            headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"}
            async with aiohttp.ClientSession(timeout=timeout, headers=headers) as sess:
                async with sess.get(url) as resp:
                    if resp.status != 200:
                        return False, f"下载失败 HTTP {resp.status}"
                    data = await resp.read()
            return await self.ingest_image_bytes(data, summary=summary, source_group=source_group)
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
        with sqlite3.connect(self.db_path) as conn:
            if conn.execute("SELECT id FROM stickers WHERE id=?", (sid,)).fetchone():
                return False, "已存在相同商城表情"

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

        def _save() -> None:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO stickers
                    (id, kind, mface_json, summary, caption, tags, embedding, source_group, created_at)
                    VALUES (?, 'mface', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (sid, payload_json, label, label, label, vec_blob, source_group, time.time()),
                )
                self._enforce_capacity(conn)
                conn.commit()

        await asyncio.to_thread(_save)
        logger.info(f"[sticker_vault] 新收录商城表情 {sid}: {label}")
        return True, f"已收录商城表情: {label}"

    async def search(self, query: str, top_k: int = 3) -> List[Dict[str, Any]]:
        """语义向量 + 关键词混合检索，返回最契合语境的表情包候选。"""
        q = str(query or "").strip()
        if not q:
            return []

        def _load_all() -> List[Dict[str, Any]]:
            with sqlite3.connect(self.db_path) as conn:
                conn.row_factory = sqlite3.Row
                return [dict(r) for r in conn.execute("SELECT * FROM stickers").fetchall()]

        rows = await asyncio.to_thread(_load_all)
        if not rows:
            return []

        q_vec = await self._gemini_embed(q)
        q_tokens = [t for t in re.split(r"[\s,，、/]+", q.lower()) if t]

        scored: List[Tuple[float, Dict[str, Any]]] = []
        now = time.time()
        for row in rows:
            # 若是文件类且本地文件已不存在则跳过
            if row["kind"] == "image" and (not row["file_path"] or not Path(row["file_path"]).exists()):
                continue

            hay = f"{row.get('caption', '')} {row.get('tags', '')} {row.get('summary', '')}".lower()
            kw_score = 0.0
            if q.lower() in hay:
                kw_score += 0.45
            else:
                for tok in q_tokens:
                    if tok in hay:
                        kw_score += 0.25
                # 字符双元组重叠兜底（纯中文无空格分词）
                if kw_score == 0.0 and len(q) >= 2:
                    bigrams = [q[i : i + 2].lower() for i in range(len(q) - 1)]
                    hits = sum(1 for bg in bigrams if bg in hay)
                    kw_score += min(0.35, 0.12 * hits)

            vec_score = 0.0
            if q_vec and row.get("embedding"):
                vec_score = _cosine_sim(q_vec, _unpack_vec(row["embedding"]))

            # 轻微新鲜度惩罚，防止老发同一张图
            recency_penalty = 0.08 if (now - float(row.get("last_used_at") or 0)) < 600 else 0.0
            total = (vec_score * 0.72 + kw_score * 0.45 if q_vec else kw_score) - recency_penalty
            scored.append((total, row))

        scored.sort(key=lambda x: x[0], reverse=True)
        out: List[Dict[str, Any]] = []
        for score, row in scored[: max(1, top_k)]:
            item = dict(row)
            item.pop("embedding", None)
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

        def _touch() -> None:
            with sqlite3.connect(self.db_path) as conn:
                conn.execute(
                    "UPDATE stickers SET use_count = use_count + 1, last_used_at = ? WHERE id = ?",
                    (time.time(), chosen["id"]),
                )
                conn.commit()

        await asyncio.to_thread(_touch)
        return chosen
