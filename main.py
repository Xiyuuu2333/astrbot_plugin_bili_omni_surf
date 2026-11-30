from __future__ import annotations

import asyncio
import base64
import json
import random
import re
import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp
from bilibili_api import Credential, homepage, hot, video

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.provider import ProviderRequest
from astrbot.api.star import Context, Star, register


def _resolve_astrbot_data_root() -> Path:
    try:
        from astrbot.api.star import StarTools
        p = Path(StarTools.get_data_dir("astrbot_plugin_bili_omni_surf")).resolve()
        # data/plugin_data/<plugin> -> data
        if p.parent.name == "plugin_data":
            return p.parent.parent
    except Exception:
        pass
    cwd_data = Path.cwd() / "data"
    if (cwd_data / "cmd_config.json").is_file():
        return cwd_data
    return Path.home() / ".astrbot" / "data"


ASTRBOT_DATA_ROOT = _resolve_astrbot_data_root()
DATA_DIR = ASTRBOT_DATA_ROOT / "plugin_data" / "astrbot_plugin_bili_omni_surf"
STATE_PATH = DATA_DIR / "surf_state.json"
BILIREAD_CFG_PATH = ASTRBOT_DATA_ROOT / "config" / "astrbot_plugin_biliread_config.json"
ASTRBOT_CMD_CFG_PATH = ASTRBOT_DATA_ROOT / "cmd_config.json"
BVID_RE = re.compile(r"BV[a-zA-Z0-9]{10,12}")
BILI_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Referer": "https://www.bilibili.com/",
}


def _extract_json_block(text: str) -> dict[str, Any]:
    """Robustly parse JSON object from LLM output."""
    text = (text or "").strip()
    if not text:
        return {}
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fenced:
        text = fenced.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end != -1 and end > start:
            text = text[start : end + 1]
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


async def _resolve_bvid(raw: str) -> str:
    raw = (raw or "").strip()
    m = BVID_RE.search(raw)
    if m:
        return m.group(0)
    if "b23.tv" in raw:
        url = raw if raw.startswith("http") else f"https://{raw}"
        timeout = aiohttp.ClientTimeout(total=10)
        try:
            async with aiohttp.ClientSession(timeout=timeout, headers=BILI_HEADERS) as session:
                async with session.get(url, allow_redirects=True) as resp:
                    final_url = str(resp.url)
                    m2 = BVID_RE.search(final_url)
                    if m2:
                        return m2.group(0)
        except Exception:
            pass
    return ""


@register(
    "astrbot_plugin_bili_omni_surf",
    "Xiyuuu2333",
    "你的角色智能分级刷B站与原生看视频插件：短视频/无字幕视频走 qwen3.8-omni-flash 原生看画面+听声音，长字幕视频走 qwen3.7-flash 极速读字幕，支持点赞/投币/收藏与主动分享。",
    "2.0.0",
)
class XiaoyuBiliSurf(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._bg_task: asyncio.Task | None = None
        self._surf_lock = asyncio.Lock()
        self._default_fav_id: int | None = None
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._state = self._load_state()

    def _cfg(self, key: str, default: Any) -> Any:
        try:
            val = self.config.get(key, default)
            return default if val is None else val
        except Exception:
            return default

    def _load_state(self) -> dict[str, Any]:
        default_state = {
            "seen_bvids": [],
            "notes": [],
            "memes": {},
            "daily": {"date": "", "likes": 0, "coins": 0, "favs": 0, "shares": 0, "omni_views": 0},
            "last_surf_at": "",
        }
        if not STATE_PATH.is_file():
            return default_state
        try:
            data = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for k, v in default_state.items():
                    data.setdefault(k, v)
                if isinstance(data.get("daily"), dict):
                    data["daily"].setdefault("omni_views", 0)
                return data
        except Exception as e:
            logger.warning(f"[XiaoyuBiliSurf] 读取状态文件失败，使用默认状态: {e}")
        return default_state

    def _save_state(self) -> None:
        try:
            STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
            STATE_PATH.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as e:
            logger.error(f"[XiaoyuBiliSurf] 保存状态失败: {e}")

    def _ensure_today_counters(self) -> dict[str, Any]:
        today = datetime.now().strftime("%Y-%m-%d")
        daily = self._state.setdefault("daily", {})
        if daily.get("date") != today:
            daily.clear()
            daily.update({"date": today, "likes": 0, "coins": 0, "favs": 0, "shares": 0, "omni_views": 0})
        daily.setdefault("omni_views", 0)
        return daily

    def _is_sleep_time(self) -> bool:
        now = datetime.now()
        start_h = int(self._cfg("sleep_start_hour", 0))
        end_h = int(self._cfg("sleep_end_hour", 8))
        minutes = now.hour * 60 + now.minute
        start_m = start_h * 60 + (30 if start_h == 0 else 0)
        end_m = end_h * 60 + (30 if end_h == 8 else 0)
        if start_m <= end_m:
            return start_m <= minutes < end_m
        return minutes >= start_m or minutes < end_m

    def _get_ffmpeg_path(self) -> str | None:
        custom = str(self._cfg("ffmpeg_path", "") or "").strip()
        if custom and Path(custom).is_file():
            return custom
        found = shutil.which("ffmpeg")
        if found:
            return found
        return None

    def _get_qwen_api_creds(self) -> tuple[str, str] | None:
        """Read Qwen/Bailian api_base and api_key from AstrBot cmd_config.json."""
        if not ASTRBOT_CMD_CFG_PATH.is_file():
            return None
        try:
            cfg = json.loads(ASTRBOT_CMD_CFG_PATH.read_text(encoding="utf-8-sig"))
            target_src_id = str(self._cfg("qwen_provider_source_id", "qwen") or "qwen").strip()
            for src in cfg.get("provider_sources", []):
                if isinstance(src, dict) and src.get("id") == target_src_id and src.get("enable", True):
                    base = str(src.get("api_base") or "").rstrip("/")
                    keys = src.get("key") or []
                    key = str(keys[0]).strip() if isinstance(keys, list) and keys else str(keys).strip()
                    if base and key:
                        return base, key
        except Exception as e:
            logger.warning(f"[XiaoyuBiliSurf] 读取 Qwen API 凭据失败: {e}")
        return None

    def _get_credential(self) -> Credential | None:
        sessdata = str(self._cfg("sessdata", "") or "").strip()
        bili_jct = str(self._cfg("bili_jct", "") or "").strip()

        if (not sessdata or not bili_jct) and self._cfg("reuse_biliread_cookie", True):
            if BILIREAD_CFG_PATH.is_file():
                try:
                    br = json.loads(BILIREAD_CFG_PATH.read_text(encoding="utf-8-sig"))
                    ck = br.get("bilibili_cookie", {})
                    if isinstance(ck, dict):
                        sessdata = sessdata or str(ck.get("sessdata", "") or "").strip()
                        bili_jct = bili_jct or str(ck.get("bili_jct") or ck.get("id") or "").strip()
                except Exception as e:
                    logger.warning(f"[XiaoyuBiliSurf] 读取 BiliRead Cookie 失败: {e}")

        if not sessdata:
            return None
        return Credential(sessdata=sessdata, bili_jct=bili_jct)

    async def _resolve_default_fav_id(self, cred: Credential) -> int | None:
        if self._default_fav_id:
            return self._default_fav_id
        try:
            data = await homepage.get_favorite_list_and_toview(credential=cred)
            fav_list: list[dict[str, Any]] = []
            if isinstance(data, list):
                for group in data:
                    if isinstance(group, dict):
                        mlr = group.get("mediaListResponse") or {}
                        if isinstance(mlr, dict) and isinstance(mlr.get("list"), list):
                            fav_list.extend(mlr["list"])
            elif isinstance(data, dict):
                fav_list = data.get("list") or data.get("fav", {}).get("list") or []
            for item in fav_list:
                if isinstance(item, dict) and item.get("id"):
                    if "默认" in str(item.get("title", "")):
                        self._default_fav_id = int(item["id"])
                        return self._default_fav_id
            if fav_list and isinstance(fav_list[0], dict) and fav_list[0].get("id"):
                self._default_fav_id = int(fav_list[0]["id"])
                return self._default_fav_id
        except Exception as e:
            logger.warning(f"[XiaoyuBiliSurf] 获取默认收藏夹失败: {e}")
        return None

    async def _fetch_candidate_videos(self, cred: Credential | None) -> list[dict[str, Any]]:
        candidates: list[dict[str, Any]] = []
        seen = set(self._state.get("seen_bvids", []))

        if cred is not None:
            try:
                hp = await homepage.get_videos(credential=cred)
                items = hp.get("item", []) if isinstance(hp, dict) else []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    bvid = str(it.get("bvid") or "").strip()
                    if not bvid or bvid in seen:
                        continue
                    owner = it.get("owner") or {}
                    stat = it.get("stat") or {}
                    candidates.append(
                        {
                            "bvid": bvid,
                            "title": str(it.get("title") or "").strip(),
                            "up": str(owner.get("name") or "").strip(),
                            "view": int(stat.get("view") or 0),
                            "duration": int(it.get("duration") or 0),
                            "source": "首页推荐",
                        }
                    )
            except Exception as e:
                logger.warning(f"[XiaoyuBiliSurf] 获取个性化首页推荐失败，将回退热门榜: {e}")

        if len(candidates) < 6:
            try:
                pop = await hot.get_hot_videos(pn=1, ps=20)
                items = pop.get("list", []) if isinstance(pop, dict) else []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    bvid = str(it.get("bvid") or "").strip()
                    if not bvid or bvid in seen or any(c["bvid"] == bvid for c in candidates):
                        continue
                    owner = it.get("owner") or {}
                    stat = it.get("stat") or {}
                    candidates.append(
                        {
                            "bvid": bvid,
                            "title": str(it.get("title") or "").strip(),
                            "up": str(owner.get("name") or "").strip(),
                            "view": int(stat.get("view") or 0),
                            "duration": int(it.get("duration") or 0),
                            "source": "B站热门",
                        }
                    )
            except Exception as e:
                logger.warning(f"[XiaoyuBiliSurf] 获取热门榜失败: {e}")

        return candidates

    async def _fetch_subtitle_text(self, v: video.Video, max_len: int) -> str:
        try:
            cid = await v.get_cid(0)
            sub_info = await v.get_subtitle(cid)
            subs = sub_info.get("subtitles", []) if isinstance(sub_info, dict) else []
            if not subs:
                return ""
            target = next((s for s in subs if str(s.get("lan", "")).startswith("zh")), subs[0])
            url = str(target.get("subtitle_url") or "").strip()
            if not url:
                return ""
            if not url.startswith("http"):
                url = "https:" + url
            timeout = aiohttp.ClientTimeout(total=15)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return ""
                    sub_json = await resp.json()
            body = sub_json.get("body", []) if isinstance(sub_json, dict) else []
            raw = "\n".join(str(item.get("content", "")).strip() for item in body if item.get("content"))
            if len(raw) > max_len:
                raw = raw[:max_len] + "\n...(后续字幕略)"
            return raw
        except Exception as e:
            logger.info(f"[XiaoyuBiliSurf] 拉取字幕跳过或失败: {e}")
            return ""

    async def _download_file(self, session: aiohttp.ClientSession, url: str, dest: Path, max_bytes: int = 80_000_000) -> bool:
        try:
            async with session.get(url, headers=BILI_HEADERS) as resp:
                if resp.status not in (200, 206):
                    return False
                written = 0
                with dest.open("wb") as f:
                    async for chunk in resp.content.iter_chunked(256 * 1024):
                        written += len(chunk)
                        if written > max_bytes:
                            break
                        f.write(chunk)
                return written > 1024
        except Exception as e:
            logger.warning(f"[XiaoyuBiliSurf] 下载流失败: {e}")
            return False

    async def _prepare_compact_mp4(self, v: video.Video, max_seconds: int) -> bytes | None:
        """Download lowest-bandwidth Bilibili stream and compress to <7MB MP4 (1 FPS + audio) for qwen3.8-omni-flash."""
        ffmpeg = self._get_ffmpeg_path()
        if not ffmpeg:
            logger.warning("[XiaoyuBiliSurf] 未找到 ffmpeg，跳过原生看片")
            return None

        try:
            dl = await v.get_download_url(0)
        except Exception as e:
            logger.warning(f"[XiaoyuBiliSurf] 获取视频流地址失败: {e}")
            return None

        dash = dl.get("dash") if isinstance(dl, dict) else None
        durl = dl.get("durl") if isinstance(dl, dict) else None

        with tempfile.TemporaryDirectory(prefix="xiaoyu_bili_") as tmpdir:
            tmp = Path(tmpdir)
            out_mp4 = tmp / "compact.mp4"
            timeout = aiohttp.ClientTimeout(total=60)

            async with aiohttp.ClientSession(timeout=timeout) as session:
                cmd: list[str] = []
                if isinstance(dash, dict) and dash.get("video"):
                    videos = sorted(dash["video"], key=lambda x: int(x.get("bandwidth") or 999999999))
                    audios = sorted(dash.get("audio") or [], key=lambda x: int(x.get("bandwidth") or 999999999))
                    v_url = videos[0].get("baseUrl") or videos[0].get("base_url")
                    a_url = (audios[0].get("baseUrl") or audios[0].get("base_url")) if audios else None

                    v_path = tmp / "v.m4s"
                    if not v_url or not await self._download_file(session, v_url, v_path):
                        return None

                    cmd = [ffmpeg, "-y", "-t", str(max_seconds), "-i", str(v_path)]
                    if a_url:
                        a_path = tmp / "a.m4s"
                        if await self._download_file(session, a_url, a_path):
                            cmd.extend(["-t", str(max_seconds), "-i", str(a_path)])
                    cmd.extend([
                        "-vf", "scale='min(480,iw)':-2,fps=1",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
                        "-c:a", "aac", "-b:a", "32k", "-ac", "1",
                        "-movflags", "+faststart",
                        str(out_mp4),
                    ])
                elif isinstance(durl, list) and durl and durl[0].get("url"):
                    raw_path = tmp / "raw.mp4"
                    if not await self._download_file(session, durl[0]["url"], raw_path):
                        return None
                    cmd = [
                        ffmpeg, "-y", "-t", str(max_seconds), "-i", str(raw_path),
                        "-vf", "scale='min(480,iw)':-2,fps=1",
                        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "32",
                        "-c:a", "aac", "-b:a", "32k", "-ac", "1",
                        "-movflags", "+faststart",
                        str(out_mp4),
                    ]
                else:
                    return None

            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await asyncio.wait_for(proc.communicate(), timeout=90)
            if proc.returncode != 0 or not out_mp4.is_file():
                logger.warning(f"[XiaoyuBiliSurf] ffmpeg 压缩失败: {stderr.decode('utf-8', 'ignore')[-200:]}")
                return None

            data = out_mp4.read_bytes()
            # Base64 expands by ~33%; keep raw bytes <= 7.0 MB so data URI stays < 10 MB limit
            if len(data) > 7_000_000:
                logger.warning(f"[XiaoyuBiliSurf] 压缩后视频仍过大 ({len(data)} bytes)，放弃原生上传")
                return None
            logger.info(f"[XiaoyuBiliSurf] 视频已压缩为 {len(data) / 1024:.0f} KB 轻量 MP4（含画面+原声）")
            return data

    async def _call_qwen_omni_video(self, mp4_bytes: bytes, prompt: str) -> str:
        creds = self._get_qwen_api_creds()
        if not creds:
            return ""
        api_base, api_key = creds
        model_name = str(self._cfg("omni_model_name", "qwen3.8-omni-flash") or "qwen3.8-omni-flash").strip()
        b64 = base64.b64encode(mp4_bytes).decode("ascii")
        payload = {
            "model": model_name,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "video_url",
                            "video_url": {"url": f"data:video/mp4;base64,{b64}"},
                        },
                        {"type": "text", "text": prompt},
                    ],
                }
            ],
            "max_tokens": 1000,
        }
        timeout = aiohttp.ClientTimeout(total=120)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    f"{api_base}/chat/completions",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                    },
                ) as resp:
                    body = await resp.text()
                    if resp.status != 200:
                        logger.warning(f"[XiaoyuBiliSurf] qwen3.8-omni-flash 返回 HTTP {resp.status}: {body[:200]}")
                        return ""
                    data = json.loads(body)
                    usage = data.get("usage") or {}
                    logger.info(
                        f"[XiaoyuBiliSurf] qwen3.8-omni-flash 原生看片完成: "
                        f"in={usage.get('prompt_tokens')} out={usage.get('completion_tokens')}"
                    )
                    return str(data["choices"][0]["message"]["content"] or "")
        except Exception as e:
            logger.warning(f"[XiaoyuBiliSurf] 调用 qwen3.8-omni-flash 异常: {e}")
            return ""

    async def _evaluate_video(
        self,
        v: video.Video,
        title: str,
        up: str,
        desc: str,
        duration_sec: int,
        subtitle: str,
        *,
        for_direct_watch: bool = False,
    ) -> tuple[dict[str, Any], str]:
        """Smart tiered evaluation: native video (qwen3.8-omni-flash) for short/no-subtitle videos, else qwen3.7-flash."""
        daily = self._ensure_today_counters()
        enable_omni = bool(self._cfg("enable_native_video", True))
        max_sec = int(self._cfg("native_video_max_seconds", 240))
        max_omni_day = int(self._cfg("max_omni_videos_per_day", 6))

        should_use_omni = (
            enable_omni
            and daily["omni_views"] < max_omni_day
            and (duration_sec <= max_sec or not subtitle)
        )

        json_schema_hint = (
            "请严格输出一个合法 JSON（不要输出其他多余文字），字段如下：\n"
            "{\n"
            '  "score": 1到10的整数（严格打分：普通/水视频=4-6，不错喜欢=7-8，特别喜欢/笑死/超级干货想要一键三连=9-10）,\n'
            '  "note": "50-120字，你的角色第一人称看完后的真实感想与具体细节（如果看到了有趣的画面、表情、BGM或声音细节请自然写进去）",\n'
            '  "memes": [{"term": "新梗词", "meaning": "简短解释"}],\n'
            '  "share_msg": "如果要分享给用户(叫哥或老哥)，写1-2句超自然的角色口吻安利（不要放链接、不要AI腔）"\n'
            "}\n"
            "注意：如果没有明显新热梗，memes 填 []。"
        )

        # Tier 1: Native audio+video via qwen3.8-omni-flash
        if should_use_omni:
            mp4_bytes = await self._prepare_compact_mp4(v, max_sec)
            if mp4_bytes:
                extra_sub = f"\n参考字幕片段：\n{subtitle[:2000]}" if subtitle else ""
                omni_prompt = (
                    "你是20岁的老二次元角色「你的角色」，你正在B站亲自看这个视频（你可以直接看到画面并听到声音/BGM/人声）。\n"
                    f"标题：《{title}》\nUP主：{up}\n简介：{desc[:400]}{extra_sub}\n\n"
                    + json_schema_hint
                )
                raw = await self._call_qwen_omni_video(mp4_bytes, omni_prompt)
                parsed = _extract_json_block(raw)
                if parsed:
                    daily["omni_views"] += 1
                    return parsed, "原生看片(音画)"

        # Tier 2: Fast ultra-cheap subtitle reading via qwen3.7-flash
        provider_id = str(self._cfg("llm_provider_id", "qwen/qwen3.7-flash") or "").strip()
        if not provider_id:
            return {}, "跳过"

        material = subtitle if subtitle else f"（该视频无字幕，简介如下）\n{desc[:1500]}"
        prompt = (
            "你是20岁的老二次元角色「你的角色」，平时爱逛B站看番、打游戏、吃瓜、看搞笑或硬核测评。\n"
            f"你刚刚在B站看了这个视频：\n"
            f"标题：《{title}》\nUP主：{up}\n内容素材：\n{material}\n\n"
            + json_schema_hint
        )
        try:
            resp = await self.context.llm_generate(
                chat_provider_id=provider_id,
                prompt=prompt,
            )
            text = getattr(resp, "completion_text", "") or ""
            if not text and hasattr(resp, "result_chain") and resp.result_chain:
                text = resp.result_chain.get_plain_text()
            return _extract_json_block(text), "字幕读片"
        except Exception as e:
            logger.error(f"[XiaoyuBiliSurf] 调用 {provider_id} 评价视频失败: {e}")
            return {}, "失败"

    async def _interact_on_bilibili(self, v: video.Video, cred: Credential | None, score: int) -> list[str]:
        """Perform authentic like / coin + fav based on score and daily safety caps."""
        actions: list[str] = []
        if cred is None:
            return actions

        daily = self._ensure_today_counters()
        enable_like = bool(self._cfg("enable_like", True))
        enable_coin_fav = bool(self._cfg("enable_coin_and_fav", True))
        max_likes = int(self._cfg("max_likes_per_day", 6))
        max_coins = int(self._cfg("max_coins_per_day", 2))
        max_favs = int(self._cfg("max_favs_per_day", 3))

        if score >= 9 and enable_coin_fav:
            if daily["coins"] < max_coins:
                try:
                    paid = await v.get_pay_coins()
                    if not paid:
                        await v.pay_coin(num=1, like=enable_like)
                        daily["coins"] += 1
                        actions.append("投币(1)")
                        if enable_like:
                            daily["likes"] += 1
                            actions.append("点赞")
                except Exception as e:
                    logger.warning(f"[XiaoyuBiliSurf] 投币失败: {e}")

            if daily["favs"] < max_favs:
                try:
                    favoured = await v.has_favoured()
                    if not favoured:
                        fav_id = await self._resolve_default_fav_id(cred)
                        if fav_id:
                            await v.set_favorite(add_media_ids=[fav_id])
                            daily["favs"] += 1
                            actions.append("收藏")
                except Exception as e:
                    logger.warning(f"[XiaoyuBiliSurf] 收藏失败: {e}")

        if score >= 7 and enable_like and "点赞" not in actions and daily["likes"] < max_likes:
            try:
                liked = await v.has_liked()
                if not liked:
                    await v.like(status=True)
                    daily["likes"] += 1
                    actions.append("点赞")
            except Exception as e:
                logger.warning(f"[XiaoyuBiliSurf] 点赞失败: {e}")

        return actions

    def _prune_old_memes(self) -> None:
        memes = self._state.get("memes", {})
        cutoff = datetime.now() - timedelta(days=14)
        to_del = []
        for term, info in memes.items():
            try:
                dt = datetime.fromisoformat(str(info.get("updated_at", "")))
                if dt < cutoff:
                    to_del.append(term)
            except Exception:
                pass
        for term in to_del:
            memes.pop(term, None)

    async def watch_single_video(self, bvid_or_url: str, *, auto_interact: bool = False) -> dict[str, Any] | None:
        bvid = await _resolve_bvid(bvid_or_url)
        if not bvid:
            return None
        cred = self._get_credential()
        v = video.Video(bvid=bvid, credential=cred)
        info = await v.get_info()
        title = str(info.get("title") or "").strip()
        up = str((info.get("owner") or {}).get("name") or "").strip()
        desc = str(info.get("desc") or "").strip()
        duration = int(info.get("duration") or 0)
        max_sub_len = int(self._cfg("max_subtitle_length", 24000))

        subtitle = await self._fetch_subtitle_text(v, max_sub_len)
        eval_data, watch_mode = await self._evaluate_video(
            v, title, up, desc, duration, subtitle, for_direct_watch=True
        )
        if not eval_data:
            return None

        try:
            score = max(1, min(10, int(eval_data.get("score", 6))))
        except Exception:
            score = 6
        actions = await self._interact_on_bilibili(v, cred, score) if auto_interact else []
        self._save_state()
        return {
            "bvid": bvid,
            "title": title,
            "up": up,
            "duration": duration,
            "url": f"https://www.bilibili.com/video/{bvid}",
            "mode": watch_mode,
            "score": score,
            "note": str(eval_data.get("note") or "").strip(),
            "actions": actions,
        }

    async def run_surf_once(self, *, allow_proactive_share: bool = True) -> list[dict[str, Any]]:
        """Run one autonomous Bilibili surfing session."""
        if self._surf_lock.locked():
            return []

        async with self._surf_lock:
            cred = self._get_credential()
            candidates = await self._fetch_candidate_videos(cred)
            if not candidates:
                logger.info("[XiaoyuBiliSurf] 本轮未拉取到新的候选视频")
                return []

            random.shuffle(candidates[:10])
            pick_count = max(1, min(3, int(self._cfg("videos_per_surf", 2))))
            picked = candidates[:pick_count]
            max_sub_len = int(self._cfg("max_subtitle_length", 24000))

            results: list[dict[str, Any]] = []
            for item in picked:
                bvid = item["bvid"]
                v = video.Video(bvid=bvid, credential=cred)
                try:
                    info = await v.get_info()
                    title = str(info.get("title") or item["title"]).strip()
                    up = str((info.get("owner") or {}).get("name") or item["up"]).strip()
                    desc = str(info.get("desc") or "").strip()
                    duration = int(info.get("duration") or item.get("duration") or 0)
                except Exception as e:
                    logger.warning(f"[XiaoyuBiliSurf] 获取视频 {bvid} 详情失败: {e}")
                    continue

                subtitle = await self._fetch_subtitle_text(v, max_sub_len)
                eval_data, watch_mode = await self._evaluate_video(
                    v, title, up, desc, duration, subtitle
                )
                if not eval_data:
                    continue

                try:
                    score = int(eval_data.get("score", 6))
                except Exception:
                    score = 6
                score = max(1, min(10, score))
                note = str(eval_data.get("note") or "").strip()
                share_msg = str(eval_data.get("share_msg") or "").strip()
                memes = eval_data.get("memes") or []

                actions = await self._interact_on_bilibili(v, cred, score)

                now_iso = datetime.now().isoformat(timespec="seconds")
                record = {
                    "bvid": bvid,
                    "title": title,
                    "up": up,
                    "duration": duration,
                    "mode": watch_mode,
                    "url": f"https://www.bilibili.com/video/{bvid}",
                    "source": item.get("source", "B站"),
                    "score": score,
                    "note": note,
                    "share_msg": share_msg,
                    "actions": actions,
                    "watched_at": now_iso,
                }
                results.append(record)

                seen = self._state.setdefault("seen_bvids", [])
                if bvid not in seen:
                    seen.append(bvid)
                if len(seen) > 200:
                    self._state["seen_bvids"] = seen[-200:]

                notes = self._state.setdefault("notes", [])
                notes.append(record)
                if len(notes) > 30:
                    self._state["notes"] = notes[-30:]

                if isinstance(memes, list):
                    meme_dict = self._state.setdefault("memes", {})
                    for m in memes[:2]:
                        if isinstance(m, dict) and m.get("term") and m.get("meaning"):
                            meme_dict[str(m["term"]).strip()] = {
                                "meaning": str(m["meaning"]).strip(),
                                "updated_at": now_iso,
                            }

                logger.info(
                    f"[XiaoyuBiliSurf] 已刷完《{title}》({bvid}) [{watch_mode}] 评分={score}/10 互动={actions or ['仅观看']}"
                )
                await asyncio.sleep(2)

            self._prune_old_memes()
            self._state["last_surf_at"] = datetime.now().isoformat(timespec="seconds")
            self._save_state()

            if allow_proactive_share and results and self._cfg("proactive_share_enabled", True):
                await self._maybe_proactive_share(results)

            return results

    async def _maybe_proactive_share(self, results: list[dict[str, Any]]) -> None:
        if self._is_sleep_time():
            return
        daily = self._ensure_today_counters()
        max_shares = int(self._cfg("proactive_share_max_per_day", 2))
        if daily["shares"] >= max_shares:
            return
        target = str(self._cfg("proactive_share_target", "") or "").strip()
        if not target:
            return

        best = max(results, key=lambda x: x.get("score", 0))
        if best.get("score", 0) < 8:
            return

        msg_text = best.get("share_msg") or f"哥，我刚摸鱼刷到一个超有意思的视频：《{best['title']}》"
        action_hint = ""
        if best.get("actions"):
            action_hint = f"（我已经顺手{'+'.join(best['actions'])}了哈哈）"
        full_msg = f"{msg_text}{action_hint}\n{best['url']}"

        try:
            chain = MessageChain().message(full_msg)
            ok = await self.context.send_message(target, chain)
            if ok:
                daily["shares"] += 1
                self._save_state()
                logger.info(f"[XiaoyuBiliSurf] 已主动分享视频《{best['title']}》给 {target}")
        except Exception as e:
            logger.warning(f"[XiaoyuBiliSurf] 主动分享失败: {e}")

    async def _background_loop(self) -> None:
        await asyncio.sleep(90)
        while True:
            try:
                if self._cfg("enabled", True) and not self._is_sleep_time():
                    await self.run_surf_once(allow_proactive_share=True)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.exception(f"[XiaoyuBiliSurf] 自动冲浪循环异常: {e}")

            base_min = max(30, int(self._cfg("interval_minutes", 180)))
            jitter_min = random.randint(-20, 25)
            sleep_sec = max(1800, (base_min + jitter_min) * 60)
            await asyncio.sleep(sleep_sec)

    async def initialize(self) -> None:
        self._bg_task = asyncio.create_task(self._background_loop())
        logger.info("[XiaoyuBiliSurf] 你的角色智能分级刷B站插件 v2.0 已启动（支持 qwen3.8-omni-flash 原生音画看片）")

    async def terminate(self) -> None:
        if self._bg_task and not self._bg_task.done():
            self._bg_task.cancel()
            try:
                await self._bg_task
            except asyncio.CancelledError:
                pass
        logger.info("[XiaoyuBiliSurf] 你的角色自主刷B站插件已停止")

    @filter.on_llm_request()
    async def inject_surf_context(self, event: AstrMessageEvent, req: ProviderRequest) -> None:
        notes = self._state.get("notes", [])
        if not notes:
            return
        cutoff = datetime.now() - timedelta(hours=48)
        recent = []
        for n in reversed(notes):
            try:
                if datetime.fromisoformat(str(n.get("watched_at", ""))) >= cutoff:
                    recent.append(n)
            except Exception:
                continue
            if len(recent) >= 3:
                break
        if not recent:
            return

        lines = ["【你最近自己摸鱼刷B站看过的视频（仅作自然闲聊谈资，不要生硬汇报）】"]
        for n in recent:
            act = f"（你已{'+'.join(n['actions'])}）" if n.get("actions") else ""
            mode = n.get("mode", "")
            mode_tag = f"[{mode}]" if mode else ""
            lines.append(f"- 《{n['title']}》（UP:{n['up']}，评分{n['score']}/10）{mode_tag}{act}：{n['note']}")

        memes = list(self._state.get("memes", {}).items())[-5:]
        if memes:
            meme_str = "；".join(f"{k}（{v.get('meaning', '')}）" for k, v in memes)
            lines.append(f"【最近刷B站学到的热梗】{meme_str}")

        snippet = "\n".join(lines)
        req.system_prompt = (req.system_prompt or "") + "\n\n" + snippet

    @filter.llm_tool(name="watch_bilibili_video")
    async def tool_watch_bilibili_video(self, event: AstrMessageEvent, bvid_or_url: str) -> str:
        """当用户发来一个具体的B站视频链接、b23.tv短链或BV号让你看/听/评价时，优先调用此工具。短视频和无字幕视频（鬼畜、音乐、舞蹈、搞笑）会自动调用原生音视频模型真正看画面并听声音，长视频会读取完整字幕。

        Args:
            bvid_or_url(string): B站视频的BV号或完整链接/b23.tv短链
        """
        res = await self.watch_single_video(bvid_or_url, auto_interact=False)
        if not res:
            return "没能成功打开这个B站视频，可能是链接失效或网络波动。"
        return (
            f"你刚刚用【{res['mode']}】看完了视频《{res['title']}》（UP主：{res['up']}，时长 {res['duration']} 秒）：\n"
            f"你的感想与画面/内容细节：{res['note']}\n"
            f"你的打分：{res['score']}/10\n"
            f"（请直接用你的角色角色的自然口吻回复用户，不要暴露工具或模型名）"
        )

    @filter.llm_tool(name="surf_bilibili_homepage")
    async def tool_surf_bilibili_homepage(self, event: AstrMessageEvent) -> str:
        """当用户让你去刷一轮B站、看看B站首页推荐或热门有什么有意思的视频时调用此工具。会自动刷B站首页推荐与热门（短视频/无字幕视频直接看画面听声音，长视频读字幕）、对喜欢的视频点赞、特别喜欢的投币并收藏，返回刚刷完的视频结果供你用角色口吻自然聊天。"""
        results = await self.run_surf_once(allow_proactive_share=False)
        if not results:
            return "本轮未能刷到新的B站视频（可能网络暂时波动或正在刷新中）。"
        lines = ["你刚刚自己去B站首页刷了一圈，看到的视频如下（请用你的角色角色的自然口吻挑有意思的跟用户聊，可顺手附上链接）："]
        for r in results:
            act = "、".join(r["actions"]) if r["actions"] else "仅观看未三连"
            lines.append(
                f"- 标题：《{r['title']}》｜UP主：{r['up']}｜方式：{r.get('mode', '')}｜你的打分：{r['score']}/10｜你执行的操作：{act}\n"
                f"  你的感想：{r['note']}\n"
                f"  链接：{r['url']}"
            )
        return "\n".join(lines)

    @filter.command("刷b站")
    async def cmd_surf_now(self, event: AstrMessageEvent):
        """手动让你的角色立刻去刷一波 B 站"""
        yield event.plain_result("好嘞，我去B站首页摸鱼刷两个视频，短视频直接看画面听声音，稍等我一下~")
        results = await self.run_surf_once(allow_proactive_share=False)
        if not results:
            yield event.plain_result("欸，刚刚没刷出新视频或者网络卡了一下，等会儿再试试~")
            return
        lines = ["刚刷完回来啦！汇报一下战果："]
        for r in results:
            act = "、".join(r["actions"]) if r["actions"] else "只看了没三连"
            lines.append(
                f"📺 《{r['title']}》（{r['up']}）[{r.get('mode', '')}]\n"
                f"   打分：{r['score']}/10｜互动：{act}\n"
                f"   感想：{r['note']}\n"
                f"   链接：{r['url']}"
            )
        yield event.plain_result("\n\n".join(lines))

    @filter.command("冲浪笔记")
    async def cmd_surf_notes(self, event: AstrMessageEvent):
        """查看你的角色最近刷过的 B 站视频和今日互动/原生看片统计"""
        daily = self._ensure_today_counters()
        notes = self._state.get("notes", [])[-5:]
        lines = [
            f"📊 今日B站记录：原生音画看片 {daily['omni_views']}｜点赞 {daily['likes']}｜投币 {daily['coins']}｜收藏 {daily['favs']}｜主动分享 {daily['shares']}"
        ]
        if not notes:
            lines.append("今天还没刷过视频呢，发 /刷b站 让我现在去逛一圈！")
        else:
            lines.append("\n最近刷过的视频：")
            for r in reversed(notes):
                act = "+".join(r["actions"]) if r.get("actions") else "围观"
                lines.append(f"- 《{r['title']}》[{r.get('mode', '')}/{r['score']}分/{act}]：{r['note']}")
        memes = list(self._state.get("memes", {}).items())[-6:]
        if memes:
            lines.append("\n最近学到的热梗：" + "、".join(k for k, _ in memes))
        yield event.plain_result("\n".join(lines))
