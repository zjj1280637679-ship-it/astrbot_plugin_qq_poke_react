# Technical Specification: `astrbot_plugin_qq_poke_react` + `StickerVault`

## 1. 背景与目标
`astrbot_plugin_qq_poke_react` 是面向 AstrBot（OneBot 11 / NapCat NTQQ）的开源轻量社交微互动与自成长语义表情包插件，提供：
- 戳一戳（`group_poke` / `friend_poke` + `send_poke` 双级降级）与消息表情表态（`set_msg_emoji_like`）；
- QQ 官方小黄脸双向词典（`QQFaceRegistry`：入站 `[QQ表情:xxx]` 补译 + 出站 `[face:xxx]` 同气泡混排）；
- 自成长语义表情包库（`StickerVault`：自动静默收录动画表情包与商城表情 `mface`，通过 Gemini 识图打标签与 768 维语义向量检索斗图）。

本次架构加固目标（Wave 2）：
1. **开源去敏与零硬编码**：彻底移除源码、配置 Schema 与测试中的个人 QQ 号、个人盘符路径与实例 UUID；通过配置项 + 环境变量 + `StarTools.get_data_dir()` 实现跨平台默认路径，同时确保既有生产环境的 500 张表情库无缝零迁移复用。
2. **网络与凭据安全**：下载表情包引入 SSRF 逐跳校验（最多 2 跳手动重定向、阻止私网/云元数据、显式放行本机 NapCat 回环与公网 QQ CDN）与流式 8 MiB 硬上限；Gemini REST API 改用 `x-goog-api-key` 请求头鉴权，禁止 URL `?key=` 泄露。
3. **配额与性能稳健**：引入多 Key 轮换 + HTTP 429 指数退避（`60s → 120s → 300s`）、可配置每日收录上限、复用单一 `aiohttp.ClientSession`、SQLite WAL + `busy_timeout=5000` + `asyncio.to_thread` 异步卸载、以及带写入/淘汰/使用严格同步的内存向量缓存。
4. **优雅生命周期**：`terminate()` 完整取消并等待所有后台收录任务，并关闭复用的 HTTP 会话。

## 2. 模块架构与边界
| 文件 | 职责边界 |
| :--- | :--- |
| `main.py` | AstrBot `Star` 插件入口：配置加载与 AstrBot 全局 `admins_id` 合并、LLM 工具 `qq_social_react`、入站表情翻译/静默收录、出站 `[face:xxx]` 渲染、`/poke` `/react` `/偷图` `/表情库` 命令与 `terminate()` 清理。 |
| `sticker_vault.py` | `QQFaceRegistry` 词典解析、`resolve_vault_dir()` / `load_google_api_keys()` 路径与密钥池解析、`StickerVault` 存储/SSRF 安全下载/Gemini 识图向量化/内存向量缓存检索引擎。 |
| `action_engine.py` | OneBot 11 底层动作引擎、智能表情 ID 解析与滑动窗口防风控限频器（`RateLimiter`）。 |
| `_conf_schema.json` | 插件可视化配置 Schema（`admins_id` 默认 `[]`，新增 `sticker_vault_dir`、`napcat_mjs_path`、`daily_ingest_limit`）。 |

## 3. 配置契约与外部接口
### 3.1 路径与密钥解析优先级（零硬编码）
- **表情包目录 (`sticker_vault_dir`)**：插件配置 `sticker_vault_dir` → 环境变量 `STICKER_VAULT_DIR` → `StarTools.get_data_dir("astrbot_plugin_qq_poke_react") / "sticker_vault"` → 插件同级 `data/sticker_vault`。
- **NapCat 表情表 (`napcat_mjs_path`)**：插件配置 `napcat_mjs_path` → 环境变量 `NAPCAT_MJS_PATH` → 内置 `COMMON_FACE_ALIASES`。
- **Google Gemini Key 池**：显式参数 → 环境变量 `GEMINI_API_KEY` → 内存中 `context.get_config()["provider_sources"]`（`id == "google_free"` 或 `provider == "google"` 全部 Key 聚合去重）→ 相对路径 `parents[2]/cmd_config.json`（仅回退）。
- **管理员免冷却集合**：插件配置 `admins_id` ∪ AstrBot 全局 `context.get_config()["admins_id"]` ∪ `event.is_admin()`。

### 3.2 Gemini REST API 契约
- 识图：`POST https://generativelanguage.googleapis.com/v1beta/models/{vision_model}:generateContent`
- 向量：`POST https://generativelanguage.googleapis.com/v1beta/models/{embed_model}:embedContent`
- 鉴权：严格通过 HTTP Header `x-goog-api-key` 传递，URL 中绝不包含 `?key=`。
- 429 处理：单 Key 命中 `HTTP 429` 时记录单调时钟退避截止时间（第 1/2/3+ 次分别冷却 `60s / 120s / 300s`），自动切换池内下一个可用 Key；成功 `200` 时清零该 Key 退避计数。

## 4. 安全防线与可靠性机制
1. **SSRF 防护 (`_validate_download_url` + 手动重定向)**：
   - 仅允许 `http` / `https`；`allow_redirects=False`，手动跟随最多 `MAX_REDIRECT_HOPS = 2` 跳，每跳均重新解析与校验目标地址。
   - 显式放行本机 NapCat 回环地址（`127.0.0.1` / `localhost` / `::1`）；其余主机经 DNS 解析后若包含任意私网（RFC1918/ULA）、链路本地（含 `169.254.169.254` 云元数据）、组播、保留或未指定 IP，立即拦截。
2. **流式大小硬上限与魔数校验**：
   - 下载前校验 `Content-Length`，下载中以 64 KiB 分块流式读取（`iter_chunked(65536)`），超过 `max_file_bytes`（默认 8 MiB）立即中断；
   - 入库前通过文件头魔数（PNG / JPEG / GIF / WebP）过滤 HTML 或伪装文件，防止误入库与浪费视觉 API 额度。
3. **SHA-256 去重与每日收录上限**：
   - 先通过 `asyncio.to_thread` 查库确认 SHA-256 是否已存在，重复表情包直接返回，**0 次 Gemini API 调用且不消耗每日收录配额**；
   - 新增收录受 `daily_ingest_limit`（默认 80，`0` 表示不限）保护，跨自然日自动重置。
4. **SQLite WAL + 内存向量缓存一致性**：
   - 所有连接启用 `PRAGMA journal_mode=WAL; PRAGMA busy_timeout=5000; PRAGMA synchronous=NORMAL;`；
   - `search()` 懒加载全量向量到内存 `_vec_cache`；`ingest_image_bytes`、`ingest_mface`、`_enforce_capacity`（返回被淘汰 `evicted_ids`）与 `pick_best`（更新 `use_count`/`last_used_at`）均严格同步更新 `_vec_cache`，确保被淘汰或已删除文件的条目绝不会被检索返回。
5. **优雅停机 (`terminate()`)**：
   - 取消并 `asyncio.gather(..., return_exceptions=True)` 所有运行中的 `self._bg_tasks`，随后调用 `await self.sticker_vault.close()` 关闭复用 `aiohttp.ClientSession`。

## 5. 架构决策记录（ADR：补丁 vs 机制）
- **决策 1（路径配置化 vs 保持硬编码回退）**：选择“源码零硬编码 + 生产配置显式指定 `sticker_vault_dir`”。这样公开仓库对任意社区用户开箱即用，同时线上 500 张既有表情库零迁移无损衔接。
- **决策 2（逐跳手动重定向 + 回环例外 vs 全局禁止所有私有 IP）**：NapCat 在本机部署时可能返回 `127.0.0.1` 媒体地址；若盲目封禁 loopback 会破坏本机收图。因此采用“显式放行 loopback + 严格拦截 RFC1918 / `169.254.169.254` 云元数据 + 逐跳校验 302”，兼顾可用性与 SSRF 防御。
- **决策 3（增量同步内存向量缓存 vs 每次全表扫 SQLite）**：表情库上限 500 条时，内存向量缓存仅占 ~1.5 MB，消除高频检索时的重复磁盘读与 `struct.unpack` 开销；通过在所有写路径返回 `evicted_ids` 并同步更新缓存，从机制上杜绝脏读。

## 6. 验证与验收标准
1. **静态合规**：源码与 `_conf_schema.json` 零个人 QQ 号、零个人绝对路径、零 `?key=` URL 拼接、零 `print()` / 非规范日志器。
2. **双遍单元测试**：`test_official_audit.py` 与 `test_sticker_vault.py` 连续运行两遍全部通过（100% Mock 网络与 Gemini，隔离临时目录，不触碰生产库）。
3. **热重载验证**：通过 AstrBot Dashboard API 热重载 `astrbot_plugin_qq_poke_react`，确认 `/api/v1/plugins/failed` 为空、日志无 ERROR/WARN 且正确挂载生产 500 张表情库。
