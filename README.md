# astrbot_plugin_bili_omni_surf

> 让 AstrBot 陪伴型机器人**真正自己去刷 B 站**——能看画面、听声音、学热梗、自动点赞投币收藏，还能在聊到相关话题或刷到好玩视频时主动分享给你！

[![AstrBot](https://img.shields.io/badge/AstrBot-4.27%2B-27a7d8)](https://github.com/AstrBotDevs/AstrBot)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

---

## 核心亮点

1. **智能分级看片（真·看画面听声音 + 极致省钱）**
   - **原生音画看片（`qwen3.8-omni-flash`）**：面对 **≤ 4 分钟的短视频** 或 **无字幕视频**（鬼畜、唱见/音乐、舞蹈、纯画面搞笑、二次元手书等），自动拉取 B 站最低码率音视频流，通过本地 `ffmpeg` 极速压成 `< 7 MB` 的 480P 1 FPS 带声 MP4（无需购买 OSS），直喂全模态模型**真正看到画面细节、听见 BGM 和人声配音**！
   - **长视频极速读字幕（`qwen3.7-flash` 等）**：面对超过时长阈值且自带完整 AI 字幕的长科普、长测评视频，自动切回轻量长上下文模型读取最多 24,000 字字幕，避免爆预算。
2. **定时自主摸鱼冲浪 + 睡眠免打扰**
   - 清醒时段每 3 小时（附带随机抖动）自动刷一次个性化首页推荐 / B 站热门榜，避开夜间睡眠时段（默认 `00:30–08:30`）。
3. **真实 B 站互动（带每日安全上限）**
   - 角色按自己的真实喜好给视频打分（1–10）：
     - **喜欢（≥ 7 分）**：自动 **点赞**（默认每日上限 6 次）；
     - **特别喜欢（≥ 9 分）**：自动 **投 1 币 + 点赞 + 收藏到默认收藏夹**（默认每日上限 2 币 / 3 收藏）；
   - 操作前自动检测是否已点赞/投币/收藏，绝不重复消耗。
4. **自然融入聊天 & 主动分享**
   - 通过 `@filter.on_llm_request()` 把最近 48 小时看过的视频吐槽笔记和学到的新热梗（14 天自动淡化淘汰）悄悄注入上下文；
   - 刷到高分好玩视频（≥ 8 分）时，可按每日上限主动发私聊把链接安利给你；
   - 同时注册了两个 AI 工具（`surf_bilibili_homepage` / `watch_bilibili_video`），在聊天中直接自然说「去刷一轮 B 站」或直接丢任意 B 站链接（含 `b23.tv`）即可触发。

---

## 实测成本参考（阿里云百炼）

| 模式 | 模型 | 实测案例 | 单条参考费用 |
| --- | --- | --- | --- |
| 原生音画看片 | `qwen3.8-omni-flash` | 98 秒短视频（480P 1 FPS + 原声，压缩后 1.8 MB，输入 ~6.6K tokens） | **约 ¥0.025 / 条** |
| 长视频读字幕 | `qwen3.7-flash` | 20 分钟测评长视频字幕（输入 ~2.3K tokens） | **约 ¥0.0016 / 条** |

---

## 安装与配置

### 1. 环境准备
- AstrBot `>= 4.27.0`
- 如需开启原生音画看片，请确保系统 PATH 中已安装 `ffmpeg`（或在插件配置中指定 `ffmpeg_path`）。

### 2. 安装插件
在 AstrBot WebUI → **插件** → **安装插件** 中输入本仓库地址：
```text
https://github.com/Xiyuuu2333/astrbot_plugin_bili_omni_surf
```
安装完成后重启或重载 AstrBot 即可自动安装 `bilibili-api-python` 与 `aiohttp` 依赖。

### 3. 关键配置项
- **`sessdata` / `bili_jct`**：从已登录的 `bilibili.com` 浏览器 Cookies 中复制（如已装 `astrbot_plugin_biliread` 可直接开启 `reuse_biliread_cookie` 自动复用）；
- **`llm_provider_id`**：在 AstrBot 中选择长视频字幕总结模型（推荐 `qwen/qwen3.7-flash`）；
- **`qwen_provider_source_id` & `omni_model_name`**：填你在 AstrBot 中配置的百炼提供商源 ID（默认 `qwen`）及模型名（默认 `qwen3.8-omni-flash`）；
- **`proactive_share_enabled` & `proactive_share_target`**：如需刷到好玩视频主动私聊分享，填写目标会话 UMO（如 `onebot:FriendMessage:你的QQ号`）。

---

## 指令与自然语言用法

- **自然语言**：直接对 Bot 说「去刷一轮 B 站看看有啥好玩的」，或直接发送任意 B 站链接 / `BV` 号；
- **`/刷b站`**：手动立刻触发一轮自主刷 B 站并汇报战果；
- **`/冲浪笔记`**：查看今日原生看片/点赞/投币/收藏统计、最近看过的视频与学到的热梗。

## License

[MIT](LICENSE)
