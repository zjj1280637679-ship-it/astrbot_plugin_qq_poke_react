# -*- coding: utf-8 -*-
"""
StickerVault 与 QQPokeReactPlugin 安全加固专项单元测试套件
=============================================================================
覆盖：
1. 静态零硬编码审计（零个人路径、零个人 QQ 号、零 ?key= 查询串）
2. SQLite WAL 模式、SHA-256 去重（0 次 Gemini 调用）、容量淘汰与内存向量缓存一致性
3. ingest_image_url SSRF 防护（拦截私网/云元数据/302 跳转内网；放行公网 QQ CDN 与本机回环）
4. 流式 8 MiB 硬上限截断与非图片 HTML 载荷拒绝
5. Gemini x-goog-api-key Header 鉴权、多 Key 轮换、429 指数退避 (60s -> 120s -> 300s) 与每日收录上限
6. terminate() 取消后台任务并关闭复用 aiohttp.ClientSession；admins_id 合并 AstrBot 全局配置
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

PLUGIN_DIR = Path(__file__).resolve().parent
ASTRBOT_ROOT = PLUGIN_DIR.parent.parent.parent
PLUGINS_PARENT = PLUGIN_DIR.parent

if str(ASTRBOT_ROOT) not in sys.path:
    sys.path.insert(0, str(ASTRBOT_ROOT))
if str(PLUGINS_PARENT) not in sys.path:
    sys.path.insert(0, str(PLUGINS_PARENT))

from astrbot_plugin_qq_poke_react.main import QQPokeReactPlugin
from astrbot_plugin_qq_poke_react.sticker_vault import (
    QQFaceRegistry,
    StickerVault,
    load_google_api_keys,
    resolve_vault_dir,
)

# 构造最小合法 PNG 字节（附带可变尾字节以便生成不同 SHA-256）
_PNG_HEADER = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"


def make_png(tag: bytes = b"0") -> bytes:
    return _PNG_HEADER + b"FAKE_PNG_PAYLOAD_" + tag


class _FakeStreamContent:
    def __init__(self, chunks: List[bytes]) -> None:
        self._chunks = chunks

    async def iter_chunked(self, size: int):
        for chunk in self._chunks:
            yield chunk


class _FakeResponse:
    def __init__(
        self,
        status: int = 200,
        *,
        headers: Optional[Dict[str, str]] = None,
        json_data: Optional[Dict[str, Any]] = None,
        chunks: Optional[List[bytes]] = None,
    ) -> None:
        self.status = status
        self.headers = headers or {}
        self._json_data = json_data or {}
        self.content = _FakeStreamContent(chunks or [])

    async def json(self) -> Dict[str, Any]:
        return self._json_data

    async def __aenter__(self) -> "_FakeResponse":
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeSession:
    def __init__(self, get_handler=None, post_handler=None) -> None:
        self._get_handler = get_handler
        self._post_handler = post_handler
        self.closed = False
        self.get_calls: List[Dict[str, Any]] = []
        self.post_calls: List[Dict[str, Any]] = []

    def get(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.get_calls.append({"url": url, "kwargs": kwargs})
        if self._get_handler is None:
            return _FakeResponse(status=404)
        return self._get_handler(url, kwargs)

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.post_calls.append({"url": url, "kwargs": kwargs})
        if self._post_handler is None:
            return _FakeResponse(status=404)
        return self._post_handler(url, kwargs)

    async def close(self) -> None:
        self.closed = True


class StickerVaultHardeningTestSuite(unittest.IsolatedAsyncioTestCase):
    """StickerVault 安全加固与性能机制单元测试"""

    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.vault_dir = Path(self._tmp.name) / "vault"

    async def asyncTearDown(self) -> None:
        self._tmp.cleanup()

    # -----------------------------------------------------------------
    # 1. 静态零硬编码审计
    # -----------------------------------------------------------------

    def test_01_zero_hardcoded_personal_data_and_query_key(self) -> None:
        """源码与 _conf_schema.json 不得包含个人盘符路径、实例 UUID、硬编码 QQ 号或 ?key= 拼接"""
        forbidden_patterns = [
            (r"[A-Za-z]:[/\\]astrbot-napcat", "硬编码本机盘符路径"),
            (r"[A-Za-z]:[/\\]Users[/\\]", "硬编码用户目录路径"),
            (
                r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}",
                "硬编码实例 UUID",
            ),
            (r"\?key=", "URL 查询串拼接 API Key"),
        ]
        target_files = [
            PLUGIN_DIR / "sticker_vault.py",
            PLUGIN_DIR / "main.py",
            PLUGIN_DIR / "action_engine.py",
            PLUGIN_DIR / "_conf_schema.json",
        ]
        for fpath in target_files:
            content = fpath.read_text(encoding="utf-8")
            for pattern, desc in forbidden_patterns:
                self.assertIsNone(
                    re.search(pattern, content),
                    f"禁止{desc}出现在 {fpath.name}",
                )

        # 验证 _conf_schema.json 中 admins_id 默认值为空列表
        schema = json.loads((PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8"))
        self.assertEqual(schema["admins_id"]["default"], [])

        # 验证核心源码与 Schema 不含硬编码 9~11 位 QQ 号字面量
        qq_re = re.compile(r"\b[1-9]\d{8,10}\b")
        for fpath in (
            PLUGIN_DIR / "main.py",
            PLUGIN_DIR / "sticker_vault.py",
            PLUGIN_DIR / "_conf_schema.json",
        ):
            content = fpath.read_text(encoding="utf-8")
            self.assertIsNone(
                qq_re.search(content),
                f"禁止硬编码 9~11 位 QQ 号出现在 {fpath.name}",
            )

    def test_02_resolve_vault_dir_and_api_key_pool(self) -> None:
        """路径与多 Key 聚合解析顺序正确"""
        explicit = resolve_vault_dir(self.vault_dir)
        self.assertEqual(explicit, self.vault_dir)

        keys = load_google_api_keys(
            explicit_keys=["k_explicit"],
            astrbot_config={
                "provider_sources": [
                    {"id": "google_free", "provider": "google", "key": ["k_pool_1", "k_pool_2", "k_explicit"]},
                    {"id": "other", "provider": "openai", "key": ["k_ignore"]},
                ]
            },
        )
        self.assertEqual(keys[:3], ["k_explicit", "k_pool_1", "k_pool_2"])
        self.assertNotIn("k_ignore", keys)

        # QQFaceRegistry 无 napcat.mjs 时内置别名依然可用
        reg = QQFaceRegistry(napcat_mjs_path=None)
        self.assertEqual(reg.resolve_id("狗头"), 277)
        self.assertEqual(reg.get_name(76), "赞")

    # -----------------------------------------------------------------
    # 2. WAL 模式、SHA-256 去重与内存向量缓存一致性
    # -----------------------------------------------------------------

    async def test_03_sqlite_wal_dedup_capacity_eviction_and_cache_sync(self) -> None:
        """WAL 模式启用；重复图片 0 次 Gemini 调用；容量淘汰与 _vec_cache 严格一致"""
        fake_session = _FakeSession(
            post_handler=lambda url, kw: _FakeResponse(
                status=200,
                json_data=(
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"text": json.dumps({"caption": "猫猫震惊", "tags": "猫猫,震惊"})}
                                    ]
                                }
                            }
                        ]
                    }
                    if "generateContent" in url
                    else {"embedding": {"values": [1.0, 0.0, 0.0]}}
                ),
            )
        )
        vault = StickerVault(
            vault_dir=self.vault_dir,
            max_items=20,
            api_keys=["fake_key_1"],
            daily_ingest_limit=100,
            session_factory=lambda: fake_session,
        )
        try:
            # 验证 WAL 模式
            with sqlite3.connect(vault.db_path) as conn:
                mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")

            # 首次入库触发 2 次 Gemini（caption + embed）
            img_dup = make_png(b"dup_target")
            ok1, _ = await vault.ingest_image_bytes(img_dup)
            self.assertTrue(ok1)
            self.assertEqual(len(fake_session.post_calls), 2)

            # 重复入库：SHA-256 命中 -> 0 次 Gemini 调用，且不消耗每日配额
            prev_daily = vault._daily_ingest_count
            ok2, msg2 = await vault.ingest_image_bytes(img_dup)
            self.assertFalse(ok2)
            self.assertIn("已存在", msg2)
            self.assertEqual(len(fake_session.post_calls), 2)
            self.assertEqual(vault._daily_ingest_count, prev_daily)

            # 先执行一次 search 预热 _vec_cache
            res_before = await vault.search("猫猫震惊", top_k=3)
            self.assertEqual(len(res_before), 1)
            first_id = res_before[0]["id"]
            self.assertIsNotNone(vault._vec_cache)
            self.assertIn(first_id, vault._vec_cache)

            # 写入另外 20 张（超过 max_items=20），最早未使用的 first_id 应被淘汰
            for i in range(20):
                ok_i, _ = await vault.ingest_image_bytes(
                    make_png(f"extra_{i}".encode()),
                    caption_override=f"测试表情_{i}",
                    tags_override=f"标签_{i}",
                )
                self.assertTrue(ok_i)

            self.assertEqual(vault.count(), 20)
            self.assertNotIn(first_id, vault._vec_cache)
            # 检索“猫猫震惊”绝不能返回已被淘汰的 first_id
            res_after = await vault.search("猫猫震惊", top_k=5)
            returned_ids = [r["id"] for r in res_after]
            self.assertNotIn(first_id, returned_ids)
        finally:
            await vault.close()

    # -----------------------------------------------------------------
    # 3. SSRF 防护与流式大小硬上限 + 魔数过滤
    # -----------------------------------------------------------------

    async def test_04_ingest_image_url_ssrf_and_redirect_guards(self) -> None:
        """拦截私网/云元数据/302 跳转私网；放行公网 QQ CDN 与本机回环 NapCat"""
        png_bytes = make_png(b"cdn_ok")
        loopback_png = make_png(b"loopback_ok")

        def fake_dns(host: str, port: int) -> List[str]:
            mapping = {
                "multimedia.nt.qq.com.cn": ["183.47.101.10"],
                "evil-internal.test": ["10.0.0.5"],
                "redirect-to-meta.test": ["93.184.216.34"],
                "redirect-loop.test": ["93.184.216.34"],
            }
            return mapping.get(host, [])

        def fake_get(url: str, kw: Dict[str, Any]) -> _FakeResponse:
            self.assertFalse(kw.get("allow_redirects", True), "必须禁用自动重定向")
            if "redirect-to-meta.test" in url:
                return _FakeResponse(status=302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
            if "redirect-loop.test" in url:
                return _FakeResponse(status=302, headers={"Location": "https://redirect-loop.test/next"})
            if "127.0.0.1" in url:
                return _FakeResponse(status=200, chunks=[loopback_png])
            return _FakeResponse(status=200, chunks=[png_bytes])

        fake_session = _FakeSession(get_handler=fake_get)
        vault = StickerVault(
            vault_dir=self.vault_dir,
            api_keys=[],
            session_factory=lambda: fake_session,
            dns_resolver=fake_dns,
        )
        try:
            # 1) 直接云元数据 IP 拦截
            ok, msg = await vault.ingest_image_url("http://169.254.169.254/latest/meta-data/")
            self.assertFalse(ok)
            self.assertIn("SSRF", msg)

            # 2) 解析到私网 IP 的域名拦截
            ok, msg = await vault.ingest_image_url("https://evil-internal.test/a.png")
            self.assertFalse(ok)
            self.assertIn("SSRF", msg)

            # 3) 公网 302 跳转云元数据拦截
            ok, msg = await vault.ingest_image_url("https://redirect-to-meta.test/a.png")
            self.assertFalse(ok)
            self.assertIn("SSRF", msg)

            # 4) 超过 2 跳重定向拦截
            ok, msg = await vault.ingest_image_url("https://redirect-loop.test/start")
            self.assertFalse(ok)
            self.assertIn("重定向", msg)

            # 5) 公网 QQ CDN 放行
            ok, _ = await vault.ingest_image_url("https://multimedia.nt.qq.com.cn/download?id=1")
            self.assertTrue(ok)

            # 6) 本机 NapCat 回环放行
            ok, _ = await vault.ingest_image_url("http://127.0.0.1:3000/files/sticker.png")
            self.assertTrue(ok)
        finally:
            await vault.close()

    async def test_05_streaming_size_limit_and_non_image_reject(self) -> None:
        """超过 max_file_mb 的流式响应被立即中断；HTML 响应被魔数校验拒绝"""
        def fake_dns(host: str, port: int) -> List[str]:
            return ["183.47.101.10"]

        # 构造 1 MiB 限制下的超大流（3 * 512 KiB = 1.5 MiB）
        big_chunks = [b"\x89PNG\r\n\x1a\n" + b"A" * (512 * 1024 - 8), b"B" * (512 * 1024), b"C" * (512 * 1024)]

        def fake_get(url: str, kw: Dict[str, Any]) -> _FakeResponse:
            if "oversize" in url:
                return _FakeResponse(status=200, chunks=big_chunks)
            if "html" in url:
                return _FakeResponse(status=200, chunks=[b"<html><body>Not an image</body></html>"])
            return _FakeResponse(status=404)

        fake_session = _FakeSession(get_handler=fake_get)
        vault = StickerVault(
            vault_dir=self.vault_dir,
            max_file_mb=1,
            api_keys=[],
            session_factory=lambda: fake_session,
            dns_resolver=fake_dns,
        )
        try:
            ok_big, msg_big = await vault.ingest_image_url("https://gchat.qpic.cn/oversize.png")
            self.assertFalse(ok_big)
            self.assertIn("大小限制", msg_big)

            ok_html, msg_html = await vault.ingest_image_url("https://gchat.qpic.cn/html")
            self.assertFalse(ok_html)
            self.assertIn("非有效图片", msg_html)
            self.assertEqual(vault.count(), 0)
        finally:
            await vault.close()

    # -----------------------------------------------------------------
    # 4. Header x-goog-api-key、多 Key 429 指数退避与每日收录上限
    # -----------------------------------------------------------------

    async def test_06_gemini_header_auth_429_backoff_and_daily_limit(self) -> None:
        """验证 x-goog-api-key Header（无 ?key=）、429 指数退避切换 Key 以及 daily_ingest_limit"""
        now_clock = [1000.0]

        def fake_post(url: str, kw: Dict[str, Any]) -> _FakeResponse:
            # 断言 URL 中绝不含 ?key=，鉴权严格在 x-goog-api-key Header
            self.assertNotIn("?key=", url)
            headers = kw.get("headers") or {}
            api_key = headers.get("x-goog-api-key")
            self.assertTrue(api_key)
            if api_key == "key_bad_429":
                return _FakeResponse(status=429)
            if "generateContent" in url:
                return _FakeResponse(
                    status=200,
                    json_data={
                        "candidates": [
                            {"content": {"parts": [{"text": '{"caption":"淡定喝茶","tags":"喝茶,淡定"}'}]}}
                        ]
                    },
                )
            return _FakeResponse(status=200, json_data={"embedding": {"values": [0.5, 0.5]}})

        fake_session = _FakeSession(post_handler=fake_post)
        vault = StickerVault(
            vault_dir=self.vault_dir,
            api_keys=["key_bad_429", "key_good_200"],
            daily_ingest_limit=2,
            session_factory=lambda: fake_session,
        )
        try:
            with patch("astrbot_plugin_qq_poke_react.sticker_vault.time.monotonic", side_effect=lambda: now_clock[0]):
                ok1, _ = await vault.ingest_image_bytes(make_png(b"limit_1"))
                self.assertTrue(ok1)
                # key_bad_429 应已进入 60s 冷却
                cd_until, count_429 = vault._key_cooldowns["key_bad_429"]
                self.assertEqual(count_429, 1)
                self.assertAlmostEqual(cd_until, 1060.0)

                # 第二次退避应递增至 120s，第三次至 300s
                now_clock[0] = 1070.0
                self.assertEqual(vault._mark_key_429("key_bad_429"), 120.0)
                self.assertEqual(vault._mark_key_429("key_bad_429"), 300.0)
                self.assertEqual(vault._mark_key_429("key_bad_429"), 300.0)

                # 每日上限=2：第 2 张成功，第 3 张被拒绝
                ok2, _ = await vault.ingest_image_bytes(make_png(b"limit_2"))
                self.assertTrue(ok2)
                ok3, msg3 = await vault.ingest_image_bytes(make_png(b"limit_3"))
                self.assertFalse(ok3)
                self.assertIn("今日自动收录已达上限", msg3)
        finally:
            await vault.close()

    # -----------------------------------------------------------------
    # 5. terminate() 取消后台任务与关闭会话 + admins_id 合并
    # -----------------------------------------------------------------

    async def test_07_plugin_terminate_cancels_bg_tasks_and_closes_vault(self) -> None:
        """terminate() 必须取消所有后台任务并关闭 StickerVault HTTP 会话；admins_id 合并全局配置"""
        fake_session = _FakeSession()
        mock_ctx = MagicMock()
        mock_ctx.get_config.return_value = {"admins_id": ["555001"]}
        plugin = QQPokeReactPlugin(
            mock_ctx,
            {
                "admins_id": ["555002"],
                "sticker_vault_dir": str(self.vault_dir),
                "daily_ingest_limit": 50,
            },
        )
        plugin.sticker_vault._session_factory = lambda: fake_session
        await plugin.sticker_vault._get_http_session()
        self.assertFalse(fake_session.closed)

        # 验证 admins_id 同时包含插件配置与 AstrBot 全局配置
        self.assertEqual(plugin.admins_id, {"555001", "555002"})

        cancelled_flag = False

        async def _hanging_bg() -> None:
            nonlocal cancelled_flag
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled_flag = True
                raise

        plugin._spawn_bg(_hanging_bg())
        await asyncio.sleep(0)
        self.assertEqual(len(plugin._bg_tasks), 1)

        await plugin.terminate()
        self.assertTrue(cancelled_flag, "terminate() 必须取消所有挂起的后台任务")
        self.assertEqual(len(plugin._bg_tasks), 0)
        self.assertTrue(fake_session.closed, "terminate() 必须关闭 StickerVault HTTP 会话")


if __name__ == "__main__":
    unittest.main()
