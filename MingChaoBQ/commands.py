"""鸣潮表情包主命令：随机 / 本地随机 / 检索 / 列表 / 帮助 / 戳一戳 / 索引更新。"""

import re
import json
import time
import uuid
import random
import shutil
import asyncio
import difflib
from typing import TypedDict
from pathlib import Path

import aiofiles

from gsuid_core.sv import SV
from gsuid_core.bot import Bot
from gsuid_core.pool import to_thread
from gsuid_core.logger import logger
from gsuid_core.models import Event, Message
from gsuid_core.segment import MessageSegment
from gsuid_core.data_store import get_res_path
from gsuid_core.ai_core.register import ai_tools
from gsuid_core.utils.image.image_tools import change_ev_image_to_bytes

from . import site_api
from .api_sync import API_DIR_NAME, file_md5, safe_name, fetch_and_save, clean_tmp_files, download_to_url
from .blocklist import is_blocked
from .whitelist import get_group_role, set_group_role, is_group_allowed
from .api_client import ApiPic
from .statistics import record_poke, record_role, get_statistics
from .utils.cache import new_cache_path
from .utils.paths import BQ_ROOT, SUPPORTED_EXTS
from .builtin_pack import ensure_pack, need_install
from .index_generator import count_pics, load_index, rebuild_index
from .mingchao_config import get_int, get_bool, set_config, get_str_list
from .utils.user_names import resolve_profiles, fill_missing_profiles
from .utils.index_types import Index, PicEntry
from .utils.render_site import render_site_search, render_site_artists
from .utils.render_search import MAX_LIST_ITEMS, render_emotion_list
from .utils.render_overview import render_artist_overview
from .mingchao_help.get_help import get_help
from .utils.render_statistics import render_poke_statistics, render_role_statistics

mcbq_sv = SV("鸣潮表情包", area="ALL", pm=6)
mcbq_admin_sv = SV("鸣潮表情包管理", area="ALL", pm=0)

# 上传时缺层的兜底目录名
_DEFAULT_ARTIST = "自定义"
_DEFAULT_ROLE = "综合"

_WW_ALIAS_FILE = get_res_path() / "XutheringWavesUID" / "alias" / "char_alias.json"


# ==================== 工具函数 ====================


def _with_meta(pic: PicEntry, artist: str, char: str, sub: str) -> PicEntry:
    """给索引里的 pic 补上检索用元信息"""
    entry = PicEntry(file=pic["file"], emotion=pic["emotion"])
    source = pic.get("source")
    if source is not None:
        entry["source"] = source
    entry["_artist"] = artist
    entry["_char"] = char
    entry["_sub"] = sub
    return entry


def _char_of(pic: PicEntry) -> str:
    """取统计用的角色名：画师目录下直接放的图没有角色目录，归为未分类。"""
    char = pic.get("_char", "")
    return "未分类" if char in ("", "_default") else char


async def _poker_profile(ev: Event) -> tuple[str, str]:
    """戳一戳的昵称与头像。meta 事件基本不带 sender 资料，缺什么就用用户库里的补。"""
    name = ""
    if "nickname" in ev.sender and isinstance(ev.sender["nickname"], str):
        name = ev.sender["nickname"].strip()
    avatar = ""
    if "avatar" in ev.sender and isinstance(ev.sender["avatar"], str):
        avatar = ev.sender["avatar"].strip()

    if not name or not avatar:
        profiles = await resolve_profiles([ev.user_id], ev.group_id)
        profile = profiles[ev.user_id] if ev.user_id in profiles else None
        if profile is not None:
            name = name or profile["name"]
            avatar = avatar or profile["icon"]
    return name or ev.user_id, avatar


async def _send_pic(bot: Bot, pic: PicEntry) -> None:
    """发送本地图片。API 来源的只发图, 本地图带【画师】角色 · 表情 标注"""
    full_path = BQ_ROOT / pic["file"]
    if not full_path.exists():
        await bot.send(f"图片文件不存在：{pic['file']}")
        return

    if pic.get("source") == "api" or pic.get("_artist", "") == "API":
        await bot.send(MessageSegment.image(full_path))
        await record_role(_char_of(pic))
        return

    artist = pic.get("_artist", "")
    char = pic.get("_char", "未知角色")
    emotion = pic.get("emotion", "")
    await bot.send([MessageSegment.text(f"【{artist}】{char} · {emotion}"), MessageSegment.image(full_path)])
    await record_role(_char_of(pic))


async def _fetch_unblocked(role: str = "", artist: str = "", pack: str = "") -> ApiPic | None:
    """取一张没被屏蔽词命中的图；API 每次都给不同的图，命中就重试几次。"""
    for _ in range(3):
        data = await fetch_and_save(role=role, artist=artist, pack=pack)
        if data is None:
            return None
        if not is_blocked(data["name"], data["role"], data["pack_slug"]):
            return data
        logger.info(f"[MingChaoBQ·屏蔽] 跳过 {data['name']}（{data['role']} / {data['pack_slug']}）")
    return None


async def _try_api(role: str = "") -> ApiPic | None:
    """从 API 获取一张，返回 {"url", "name", "role", ...} 或 None。

    超过「API 等待上限」秒就放弃并返回 None，让调用方立刻回退本地：实测 API
    首字节可达 17 秒，不设上限会把戳一戳拖到十几秒才出图。填 0 表示不限制。
    """
    if not get_bool("mcbq_api_enable"):
        return None

    limit = get_int("mcbq_api_timeout", 3)
    if limit <= 0:
        return await _fetch_unblocked(role)

    try:
        async with asyncio.timeout(limit):
            return await _fetch_unblocked(role)
    except TimeoutError:
        logger.warning(f"[MingChaoBQ·API] 等待超过 {limit}s，改用本地")
        return None
    except OSError as e:
        # 磁盘/文件被占用等本地 I/O 问题也要回退本地图，不能让戳一戳直接没反应
        logger.warning(f"[MingChaoBQ·API] 下载或保存失败，改用本地: {e!r}")
        return None


async def _send_from_api(bot: Bot, data: ApiPic) -> None:
    """发送一张 API 来源的图。只发图不带文案，优先用落盘缓存；没存下来就现下载到 cache 再发"""
    saved_path = data.get("saved_path", "")
    if saved_path and Path(saved_path).exists():
        await bot.send(MessageSegment.image(Path(saved_path)))
        await record_role(data["role"])
        return

    temp_path = new_cache_path("api", data["suffix"])
    if await download_to_url(data["url"], temp_path):
        await bot.send(MessageSegment.image(temp_path))
        await record_role(data["role"])
        return

    await bot.send("图片下载失败")


_cached_ww_alias_mtime: float = -1.0
_cached_ww_alias: dict[str, str] = {}

# 鸣潮常见角色拼音首字母缩写映射
_CHAR_PINYIN_MAP: dict[str, str] = {
    "jx": "今汐",
    "cl": "长离",
    "sar": "守岸人",
    "shr": "守岸人",
    "sh": "守岸人",
    "wln": "维里奈",
    "zz": "折枝",
    "xly": "相里要",
    "c": "椿",
    "fll": "弗洛洛",
    "yh": "釉瑚",
    "klt": "柯莱塔",
    "dj": "丹瑾",
    "ak": "安可",
    "cx": "炽霞",
    "bz": "白芷",
    "yw": "渊武",
    "mtf": "莫特斐",
    "tq": "桃祈",
    "kkl": "卡卡罗",
    "jy": "忌炎",
    "yl": "吟霖",
    "pbz": "漂泊者",
    "blt": "布兰特",
    "lkk": "洛可可",
    "zd": "赞迪",
    "fb": "菲比",
    "ktl": "坎特雷拉",
}


def _load_ww_alias() -> dict[str, str]:
    """读上游鸣潮插件的角色别名表；带 mtime 内存缓存。"""
    global _cached_ww_alias_mtime, _cached_ww_alias
    if not _WW_ALIAS_FILE.exists():
        _cached_ww_alias_mtime = -1.0
        _cached_ww_alias = {}
        return {}

    try:
        mtime = _WW_ALIAS_FILE.stat().st_mtime
    except OSError:
        return _cached_ww_alias

    if _cached_ww_alias and mtime == _cached_ww_alias_mtime:
        return _cached_ww_alias

    try:
        with open(_WW_ALIAS_FILE, "r", encoding="utf-8") as f:
            raw: object = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"[MingChaoBQ·别名] 读取失败: {e}")
        return {}

    if not isinstance(raw, dict):
        return {}

    result: dict[str, str] = {}
    for real_name, aliases in raw.items():
        if not isinstance(real_name, str) or not isinstance(aliases, list):
            continue
        for alias in aliases:
            if isinstance(alias, str) and alias.strip():
                result[alias.strip()] = real_name
        result.setdefault(real_name, real_name)

    _cached_ww_alias_mtime = mtime
    _cached_ww_alias = result
    return result


def _get_alias_map() -> dict[str, str]:
    result = dict(_load_ww_alias())
    for line in get_str_list("mcbq_char_alias"):
        if ":" not in line:
            continue
        real, aliases_str = line.split(":", 1)
        real = real.strip()
        if not real:
            continue
        for alias in aliases_str.split(","):
            alias = alias.strip()
            if alias:
                result[alias] = real
    return result


def _resolve_char_name(keyword: str) -> str:
    cleaned = keyword.strip()
    if not cleaned:
        return ""
    alias_map = _get_alias_map()
    if cleaned in alias_map:
        return alias_map[cleaned]
    lower = cleaned.lower()
    if lower in alias_map:
        return alias_map[lower]
    if lower in _CHAR_PINYIN_MAP:
        return _CHAR_PINYIN_MAP[lower]
    return cleaned


def _all_char_names(index: Index) -> set[str]:
    names: set[str] = set()
    for chars in index.values():
        names.update(c for c in chars if c != "_default")
    return names


def _match_artists(index: Index, keyword: str) -> list[str]:
    return [name for name in index if name != "API" and (keyword == name or keyword in name or name in keyword)]


def _match_chars(index: Index, keyword: str) -> list[str]:
    real_name = _resolve_char_name(keyword)
    return [real_name] if real_name in _all_char_names(index) else []


def _match_chars_fuzzy(index: Index, keyword: str) -> list[str]:
    """角色名按包含关系兜底("汐" → "今汐")"""
    real_name = _resolve_char_name(keyword)
    names = _all_char_names(index)
    if real_name in names:
        return [real_name]
    return sorted(name for name in names if keyword in name or name in keyword)


def _match_emotions(index: Index, keyword: str, fuzzy: bool = False) -> list[PicEntry]:
    results: list[PicEntry] = []
    for a_name, chars in index.items():
        for c_name, subcats in chars.items():
            for sub_name, pics in subcats.items():
                for pic in pics:
                    emo = pic["emotion"]
                    if emo == keyword or (fuzzy and keyword in emo):
                        results.append(_with_meta(pic, a_name, c_name, sub_name))
    return results


def _collect_all_pics(index: Index, artist: str | None = None, char: str | None = None) -> list[PicEntry]:
    """
    从索引里筛选图片，返回带 _artist / _char / _sub 元信息的列表。
    artist 或 char 为空时不筛选该维度。
    """
    results: list[PicEntry] = []
    for a_name, chars in index.items():
        if artist and a_name != artist:
            continue
        for c_name, subcats in chars.items():
            if char and c_name != char:
                continue
            for sub_name, pics in subcats.items():
                results.extend(_with_meta(pic, a_name, c_name, sub_name) for pic in pics)
    return results


def _take_keyword(ev: Event) -> str | None:
    """取命令参数。整句以「列表」结尾时属于列表命令，返回 None 让给它，避免同句回两次。"""
    keyword = ev.text.strip()
    return None if keyword.endswith("列表") else keyword


def _match_artist_char(index: Index, keyword: str) -> tuple[str, str, list[PicEntry]] | None:
    """把「画师 + 角色」两个词拆出来，命中则返回 (画师, 角色, 该组合下的图)。

    两个词顺序任意、名字可含空格（MIX CRAFT），所以按本地已知名字做最长前缀切分，
    并要求第二个名字切完后正好用尽整串，避免「捏捏 爱弥斯酱」这种被误判。
    """
    artists, chars = _local_names(index)

    def take(text: str, names: list[str]) -> tuple[str, str] | None:
        for name in sorted(names, key=len, reverse=True):
            rest = _strip_prefix(text, name)
            if rest is not None:
                return name, rest
        return None

    artist_first = take(keyword, artists)
    if artist_first is not None:
        char_part = take(artist_first[1], chars)
        if char_part is not None and char_part[1] == "":
            pics = _collect_all_pics(index, artist=artist_first[0], char=char_part[0])
            if pics:
                return artist_first[0], char_part[0], pics

    char_first = take(keyword, chars)
    if char_first is not None:
        artist_part = take(char_first[1], artists)
        if artist_part is not None and artist_part[1] == "":
            pics = _collect_all_pics(index, artist=artist_part[0], char=char_first[0])
            if pics:
                return artist_part[0], char_first[0], pics

    return None


# ==================== 戳一戳 ====================


@mcbq_sv.on_meta("poke")
async def on_poke(bot: Bot, ev: Event) -> None:
    target_raw: object = ev.get_meta("target_id")
    target_id = str(target_raw) if isinstance(target_raw, (str, int)) else ""
    if target_id != ev.bot_self_id:
        logger.debug(f"[MingChaoBQ·戳一戳] 不是戳我: target={target_id} self={ev.bot_self_id}")
        return

    if not is_group_allowed(ev.group_id):
        return

    sender_name, sender_avatar = await _poker_profile(ev)
    # 被戳次数与「是否自动回图」无关，关掉自动回图的群也要照常统计
    await record_poke(ev.user_id, sender_name, sender_avatar)

    if not get_bool("mcbq_poke_enable"):
        return

    role = get_group_role(ev.group_id)
    data = await _try_api(role=role)
    if data is not None:
        await _send_from_api(bot, data)
        return

    index = await load_index()
    pics = _collect_all_pics(index, char=role) if role else []
    if not pics:
        pics = _collect_all_pics(index)
    if not pics:
        logger.info("[MingChaoBQ·戳一戳] 本地索引为空，未发送")
        return
    await _send_pic(bot, random.choice(pics))


# ==================== 用户命令 ====================


@mcbq_sv.on_command(("戳一戳统计", "被戳排行", "被戳统计"), to_ai="查看戳一戳统计图")
async def cmd_poke_statistics(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return
    # 榜上有成员 QQ 号，只允许在群里看，避免私聊把别的群成员晒出来
    if not ev.group_id:
        await bot.send("该命令只能在群聊中使用。")
        return
    data = await get_statistics()
    await fill_missing_profiles(data)
    await bot.send(MessageSegment.image(await render_poke_statistics(data)))


@mcbq_sv.on_command(("表情统计", "表情发送统计", "表情排行", "发送排行"), to_ai="查看角色名发送统计图")
async def cmd_role_statistics(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return
    await bot.send(MessageSegment.image(await render_role_statistics(await get_statistics())))


@mcbq_sv.on_command(("帮助", "表情包帮助"), to_ai="查看鸣潮表情包插件的帮助图")
async def cmd_help(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return
    await bot.send(MessageSegment.image(await get_help(ev.user_pm)))


@mcbq_sv.on_command(("列表", "图库", "全部表情"), to_ai="查看全部画师与角色的概览图")
async def cmd_all_list(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return
    index = await load_index()
    await bot.send(MessageSegment.image(await render_artist_overview(index, ev.user_pm)))


@mcbq_sv.on_suffix("列表", to_ai="查看某个画师或角色的表情列表图")
async def cmd_sublist(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return

    keyword = ev.text.strip()
    # on_suffix「列表」会抢在 on_command 前面，这两个等同名命令要在这里转回去
    if not keyword:
        await cmd_all_list(bot, ev)
        return
    if keyword in _ARTIST_LIST_KEYS:
        await cmd_artist_list(bot, ev)
        return

    index = await load_index()

    pair = _match_artist_char(index, keyword)
    if pair is not None:
        artist, char, combo = pair
        await _send_with_picker(bot, combo, f"{artist} {char}", f"画师「{artist}」角色「{char}」")
        return

    matched_chars = _match_chars(index, keyword)
    if matched_chars:
        pics = [pic for name in matched_chars for pic in _collect_all_pics(index, char=name)]
        if pics:
            await _send_with_picker(bot, pics, matched_chars[0], f"角色「{'/'.join(matched_chars[:3])}」")
            return

    matched_artists = _match_artists(index, keyword)
    if matched_artists:
        pics = [pic for name in matched_artists for pic in _collect_all_pics(index, artist=name)]
        if pics:
            note = f"画师「{'/'.join(matched_artists[:3])}」"
            await _send_with_picker(bot, pics, matched_artists[0], note, group_by_char=True)
            return

    await bot.send(f"没有找到「{keyword}」相关的画师或角色。发送 bq列表 查看全部。")


def _parse_emotion_choice(text: str, total: int) -> int | None:
    """解析「表情3」「3」「第3个」这类选择，返回 0 起的下标；无效返回 None。"""
    match = re.search(r"\d+", text)
    if match is None:
        return None
    value = int(match.group())
    return value - 1 if 1 <= value <= total else None


# 画师名下列表时，每个角色最多展示几个
_PER_CHAR_LIMIT = 10
# 「拉取」单次上限的默认值，实际以控制台配置 mcbq_site_fetch_max 为准
_SITE_FETCH_MAX = 100
# 小站图片下载并发数（ticket 有时效，串行会过期；下载是主要耗时，所以开大些）
_SITE_CONCURRENCY = 10
# 小站清单翻页上限（每页 50 条；整包 / 大画师要往下翻很多页）
_SITE_MAX_PAGES = 100
# 这些写法等同「画师榜」；因为 on_suffix「列表」会抢先，得在 cmd_sublist 里转回去
_ARTIST_LIST_KEYS = {"画师", "画师榜", "画师列表", "小站画师"}
# 小站清单里偶尔缺角色名，兜底放这里而不是丢进某个真实角色目录
_UNKNOWN_ROLE = "未知角色"


def _site_fetch_max() -> int:
    """单次拉取上限，配置里填 0 表示不限制。"""
    limit = get_int("mcbq_site_fetch_max", _SITE_FETCH_MAX)
    return limit if limit > 0 else 100_000


def _sample_by_char(pics: list[PicEntry], per_char: int, limit: int) -> list[PicEntry]:
    """按角色轮流抽，单个角色最多 per_char 张，总数不超过 limit。

    画师动辄上千张（捏捏 2263 张），顺序取前 N 张会被同一个角色占满；
    轮流取才能让画师名下的每个角色都露个脸。
    """
    buckets: dict[str, list[PicEntry]] = {}
    for pic in pics:
        buckets.setdefault(_char_of(pic), []).append(pic)

    picked: list[PicEntry] = []
    for round_index in range(per_char):
        for bucket in buckets.values():
            if round_index >= len(bucket):
                continue
            picked.append(bucket[round_index])
            if len(picked) >= limit:
                return picked
    return picked


def _pick_candidates(pics: list[PicEntry], note: str, group_by_char: bool) -> tuple[list[PicEntry], str]:
    """候选列表的取法：画师名下按角色轮流取（每角色上限 10），其余顺序取前 50。"""
    if not group_by_char:
        return pics[:MAX_LIST_ITEMS], note
    sampled = _sample_by_char(pics, _PER_CHAR_LIMIT, MAX_LIST_ITEMS)
    return sampled, f"{note} · 每个角色最多 {_PER_CHAR_LIMIT} 个"


async def _send_with_picker(
    bot: Bot,
    pics: list[PicEntry],
    keyword: str,
    note: str = "",
    group_by_char: bool = False,
) -> None:
    """命中多张时先出缩略图候选让用户挑，再发选中的那张；只有一张就直接发。

    调用方负责判空（pics 为空时不会走到这里）；group_by_char 用于画师名下的
    千张图：按角色轮流取，避免整屏都是同一个角色。
    """
    if len(pics) == 1:
        await _send_pic(bot, pics[0])
        return

    candidates, sampled_note = _pick_candidates(pics, note, group_by_char)
    await bot.send(
        MessageSegment.image(
            await render_emotion_list(
                candidates,
                keyword,
                sampled_note,
                hint="回复「表情N」发送第 N 个",
                total=len(pics),
            )
        )
    )
    resp = await bot.receive_resp("请回复要发送的表情编号，例如：表情1", timeout=30)
    if resp is None:
        return
    picked = _parse_emotion_choice(resp.text, len(candidates))
    if picked is None:
        await bot.send(f"没看懂「{resp.text.strip() or '空消息'}」，请回复 表情1 ~ 表情{len(candidates)}。")
        return
    await _send_pic(bot, candidates[picked])


@mcbq_sv.on_command(("随机表情", "来一张", "随便来"), to_ai="随机发送一张鸣潮表情包，可跟画师名/角色名/表情名")
async def cmd_random(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return

    keyword = _take_keyword(ev)
    if keyword is None:
        return

    index = await load_index()

    if not keyword:
        data = await _try_api()
        if data is not None:
            await _send_from_api(bot, data)
            return
        pics = _collect_all_pics(index)
        if not pics:
            await bot.send("表情包库是空的，请先运行 bq更新索引。")
            return
        await _send_pic(bot, random.choice(pics))
        return

    matched_chars = _match_chars(index, keyword)
    matched_artists = _match_artists(index, keyword)
    matched_emotions = _match_emotions(index, keyword, fuzzy=False)
    matched_emotions_fuzzy = matched_emotions or _match_emotions(index, keyword, fuzzy=True)
    pair = _match_artist_char(index, keyword)

    # 认得出是角色、或本地完全没有对应素材时先问 API（API 关着就自然回退本地）
    if matched_chars or (not matched_artists and not pair and not matched_emotions_fuzzy):
        role_param = matched_chars[0] if matched_chars else keyword
        data = await _try_api(role=role_param)
        if data is not None:
            await _send_from_api(bot, data)
            return

    # 本命令只负责随机：关键词只用来圈定范围，要列表请用 bqXX列表
    for pics in (
        pair[2] if pair else [],
        [pic for c in matched_chars for pic in _collect_all_pics(index, char=c)],
        [pic for a in matched_artists for pic in _collect_all_pics(index, artist=a)],
        matched_emotions,
        matched_emotions_fuzzy,
    ):
        if pics:
            await _send_pic(bot, random.choice(pics))
            return

    data = await _try_site_random(keyword)
    if data is not None:
        await _send_from_api(bot, data)
        return

    hint = await _site_hint(keyword)
    await bot.send(f"没有找到「{keyword}」相关的画师、角色或表情。发送 bq列表 查看全部。{hint}")


async def _try_site_random(keyword: str) -> ApiPic | None:
    """本地没有时向小站要一张：先认角色，再认画师（都要求名字完全对上）。"""
    if not keyword.strip() or not get_bool("mcbq_site_random_fallback"):
        return None

    chars = await site_api.search_characters(keyword, limit=5)
    hit = next((c for c in chars if c["name"] == keyword), None)
    if hit is not None:
        logger.info(f"[MingChaoBQ·小站] 本地没有「{keyword}」，向小站按角色取图")
        return await _fetch_unblocked(role=hit["name"])

    artists = await site_api.list_artists(limit=100)
    artist = next((a for a in artists if a["name"] == keyword), None)
    if artist is not None:
        logger.info(f"[MingChaoBQ·小站] 本地没有「{keyword}」，向小站按画师取图")
        return await _fetch_unblocked(artist=artist["name"])
    return None


async def _site_hint(keyword: str) -> str:
    """本地没找到时去小站看一眼，告诉用户可以到哪里补素材。"""
    if not keyword.strip():
        return ""
    hit = await site_api.search_characters(keyword, limit=3)
    if not hit:
        return ""
    top = hit[0]
    return (
        f"\n小站上有「{top['name']}」（{top['count']} 张 · {top['packCount']} 个包），"
        f"可用 bq拉取角色 {top['name']} 拉到本地。"
    )


def _name_score(keyword: str, name: str) -> float:
    """错字 / 字序容错：编辑相似度与字符重合度取大者（站点只做名字子串匹配）。"""
    seq = difflib.SequenceMatcher(None, keyword, name).ratio()
    left, right = set(keyword), set(name)
    overlap = len(left & right) / len(left | right) if left and right else 0.0
    return max(seq, overlap)


def _similar_names(keyword: str, names: list[str], limit: int = 3) -> list[str]:
    """按名字相似度找候选，给「你是不是想找」用。"""
    if not keyword.strip():
        return []
    scored = sorted(
        ((_name_score(keyword, name), name) for name in names),
        key=lambda pair: pair[0],
        reverse=True,
    )
    return [name for score, name in scored[:limit] if score >= 0.5]


async def _fuzzy_character_names(keyword: str) -> list[str]:
    """本地兜底找角色：英文 slug 也认，再按名字相似度推荐（错字、字序颠倒都能兜住）。"""
    keyword = keyword.strip()
    if not keyword:
        return []
    chars = await site_api.list_characters(limit=100)
    lowered = keyword.lower()
    hits = [c["name"] for c in chars if lowered in c["slug"].lower()]
    for name in _similar_names(keyword, [c["name"] for c in chars]):
        if name not in hits:
            hits.append(name)
    return hits[:3]


async def _search_site(keyword: str) -> tuple[list[site_api.SiteCharacter], list[site_api.SitePack]]:
    """角色名子串 + 包标题子串 + 命中角色名下的包，合成一份搜索结果。"""
    chars = await site_api.search_characters(keyword, limit=10)
    packs = await site_api.search_packs(keyword, limit=20)
    # 关键词常只是角色名的一部分，packs?character 要精确名，所以用命中的角色名再补一轮包
    seen = {pack["slug"] for pack in packs}
    for char in chars[:3]:
        for pack in await site_api.list_packs_by_character(char["name"], limit=20):
            if pack["slug"] not in seen:
                seen.add(pack["slug"])
                packs.append(pack)
    packs.sort(key=lambda p: p["count"], reverse=True)
    return chars, packs


@mcbq_sv.on_command(("网站搜索", "小站搜索"), to_ai="搜索呜哇小站上的角色与表情包")
async def cmd_site_search(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return

    keyword = ev.text.strip()
    if not keyword:
        await bot.send("请提供关键词，例如：bq网站搜索 今汐")
        return

    searched = keyword
    note = ""
    chars, packs = await _search_site(keyword)
    if not chars and not packs:
        # 站点只做名字子串匹配，错字 / 字序颠倒会落空，本地找相近的再搜一轮
        similar = await _fuzzy_character_names(keyword)
        if not similar:
            await bot.send(f"小站上没有找到与「{keyword}」相关的角色或表情包。")
            return
        searched = similar[0]
        note = f"没完全匹配「{keyword}」，按相近的「{searched}」搜到这些："
        chars, packs = await _search_site(searched)
        if not chars and not packs:
            await bot.send(f"没找到「{keyword}」，相近的「{searched}」也没有结果，换个关键词试试。")
            return

    lines = [f"🔍 呜哇小站 · 搜索「{searched}」"]
    if note:
        lines.insert(0, note)
    if chars:
        clipped = "（仅显示前 8 个）" if len(chars) > 8 else ""
        lines.append(f"\n【角色】匹配到 {len(chars)} 个{clipped}")
        for item in chars[:8]:
            lines.append(f"  {item['name']}：{item['count']} 张 · {item['packCount']} 个包")
    if packs:
        total = sum(item["count"] for item in packs)
        clipped = "（仅显示前 8 个）" if len(packs) > 8 else ""
        lines.append(f"\n【表情包】{len(packs)} 个，合计 {total} 张{clipped}")
        for pack in packs[:8]:
            artist = "/".join(pack["artists"][:2]) or "官方转发"
            lines.append(f"  {pack['title'].strip()}（{pack['count']} 张 · {artist}）\n  slug: {pack['slug']}")
    lines.append("\n拉取整个包：bq拉取表情包 <包名或 slug> [张数]")
    lines.append("拉取角色：bq拉取角色 <角色名> 30")
    await bot.send("\n".join(lines))

    image = await render_site_search(searched, chars, packs)
    await bot.send(MessageSegment.image(image))


def _format_role_detail(added: dict[str, int], unit: str = "张", limit: int = 15) -> str:
    """把 {角色: 数量} 排成明细行，超过 limit 个就折叠尾巴。"""
    ordered = sorted(added.items(), key=lambda kv: (-kv[1], kv[0]))
    if not ordered:
        return ""
    head = "、".join(f"{role} {n} {unit}" for role, n in ordered[:limit])
    if len(ordered) > limit:
        rest = sum(n for _, n in ordered[limit:])
        head += f" 等 {len(ordered) - limit} 个角色共 {rest} {unit}"
    return head


def _role_dir_has(role_dir: Path, stem: str) -> bool:
    """该角色目录里是否已经有这张图（文件名以站点 id 打头）。"""
    return role_dir.exists() and next(iter(role_dir.glob(f"{stem}_*")), None) is not None


async def _download_site_emojis(items: list[site_api.SiteEmoji], api_root: Path) -> dict[str, int]:
    """并发下载小站给的 ticket 链接，返回 {角色: 新增张数}。

    每张图按它自己的角色归档：一个包里可能混着多个角色的表情，
    全塞进同一个目录会让别的角色搜不到。已经下过的 id 直接跳过，不再重复下载。
    """
    sem = asyncio.Semaphore(_SITE_CONCURRENCY)
    added: dict[str, int] = {}

    async def one(item: site_api.SiteEmoji) -> None:
        role = item["character"] or _UNKNOWN_ROLE
        role_dir = api_root / safe_name(role)
        stem = safe_name(item["id"])
        if _role_dir_has(role_dir, stem):
            return
        role_dir.mkdir(parents=True, exist_ok=True)
        fmt = item["format"].lower() if item["format"] else ""
        suffix = f".{fmt}" if f".{fmt}" in SUPPORTED_EXTS else ".gif"
        tmp = role_dir / f"tmp_{stem}_{uuid.uuid4().hex[:8]}{suffix}"
        try:
            async with sem:
                ok = await download_to_url(item["url"], tmp)
            if not ok:
                return
            # 站点同一张图可能给不同版本，光看名字不够，按内容 md5 去重才能和 API 那条路对上
            digest = await file_md5(tmp)
            target = role_dir / f"{stem}_{digest}{suffix}"
            if target.exists():
                return
            shutil.move(tmp, target)
            added[role] = added.get(role, 0) + 1
        finally:
            tmp.unlink(missing_ok=True)

    await asyncio.gather(*(one(item) for item in items))
    return added


async def _collect_site_emojis(
    character: str = "",
    artist: str = "",
    pack: str = "",
    want: int = 20,
    api_root: Path | None = None,
) -> tuple[list[site_api.SiteEmoji], int]:
    """翻页收集清单，够数就停（emojis 每页上限 50）。

    给了 api_root 就跳过本地已有的图，这样「拉 100 张」是 100 张新的；
    再发一次同样的命令会接着往下拉，而不是从第一张重新算。
    """
    out: list[site_api.SiteEmoji] = []
    scanned = 0
    page = 1
    while len(out) < want and page <= _SITE_MAX_PAGES:
        batch = await site_api.list_emojis(character=character, artist=artist, pack=pack, page=page)
        if not batch:
            break
        scanned += len(batch)
        for item in batch:
            if api_root is not None:
                role_dir = api_root / safe_name(item["character"] or _UNKNOWN_ROLE)
                if _role_dir_has(role_dir, safe_name(item["id"])):
                    continue
            out.append(item)
        page += 1
    return out[:want], scanned


async def _fetch_by_emojis(
    bot: Bot,
    label: str,
    character: str = "",
    artist: str = "",
    pack: str = "",
    want: int = 20,
    total_hint: int = 0,
) -> None:
    """按角色/画师/表情包批量拉图：一次拿 50 条清单，再并发下载（按各自角色归档）。"""
    api_root = BQ_ROOT / API_DIR_NAME
    emojis, scanned = await _collect_site_emojis(
        character=character,
        artist=artist,
        pack=pack,
        want=want,
        api_root=api_root,
    )
    if scanned == 0:
        await bot.send("没有取到表情清单（接口可能暂时不可用），稍后再试。")
        return
    if not emojis:
        await bot.send(f"「{label}」没有新图可拉：扫了 {scanned} 张，本地都已经有了。")
        return

    added_map = await _download_site_emojis(emojis, api_root)
    added = sum(added_map.values())
    if added == 0:
        await bot.send(f"「{label}」没有新增（这 {len(emojis)} 张本地都有了）。")
        return

    index: Index | None
    try:
        index = await rebuild_index()
    except OSError as e:
        logger.warning(f"[MingChaoBQ·小站] 拉取「{label}」后重建索引失败：{e}")
        index = None

    hint = f"，小站共 {total_hint} 张" if total_hint else ""
    logger.info(f"[MingChaoBQ·小站] 拉取「{label}」新增 {added} 张：{added_map}")
    if index is None:
        await bot.send(
            f"✅ 已拉取「{label}」{added} 张新表情（本次 {len(emojis)} 张候选{hint}），"
            f"但索引重建失败，稍后可用 bq更新索引 重试。"
        )
        return
    await bot.send(
        f"✅ 已拉取「{label}」{added} 张新表情（本次 {len(emojis)} 张候选{hint}）\n"
        f"📂 各角色：{_format_role_detail(added_map)}\n"
        f"所有图按各自角色存入 API/<角色>/，当前索引共 {count_pics(index)} 张。"
    )


def _parse_fetch_want(token: str | None, total: int, default: int = 20) -> tuple[int, str]:
    """拉取张数：省略=default，数字=该数字，「全部」=整包，都受 mcbq_site_fetch_max 限制。

    第二个返回值是要拼进回执的提示（写错张数时说明实际按多少拉），正常为空串。
    """
    cap = _site_fetch_max()
    if token is None:
        return min(default, cap), ""
    if token.isdigit():
        return min(max(int(token), 1), cap), ""
    if token in ("全部", "所有", "all", "ALL"):
        return (min(total, cap) if total > 0 else cap), ""
    fallback = min(default, cap)
    return fallback, f"没看懂张数「{token}」，按 {fallback} 张拉取。"


@mcbq_admin_sv.on_command(
    ("拉取角色", "网站拉取", "从网站拉取"),
    to_ai="从呜哇小站拉取某角色的表情到本地并重建索引（仅主人可用）",
)
async def cmd_fetch_role(bot: Bot, ev: Event) -> None:
    args = ev.text.strip().split()
    if not args:
        await bot.send("请提供角色名，例如：bq拉取角色 今汐 30（发「全部」拉完整角色）")
        return

    role = args[0]
    want_token = args[1] if len(args) > 1 else None

    chars = await site_api.search_characters(role, limit=5)
    hit = next((c for c in chars if c["name"] == role), chars[0] if chars else None)
    if hit is None:
        similar = await _fuzzy_character_names(role)
        if similar:
            await bot.send(
                f"小站上没有找到「{role}」。你是不是想找：{'、'.join(similar)}？\n"
                f"可用 bq拉取角色 {similar[0]} 30 再试。"
            )
            return
        await bot.send(f"小站上没有找到「{role}」，可先用 bq网站搜索 {role} 看看。")
        return
    role_name = hit["name"]
    want, want_note = _parse_fetch_want(want_token, hit["count"])
    notice = ""
    if role_name != role:
        notice += f"没找到「{role}」，按小站匹配到的「{role_name}」拉取。\n"
    if want_note:
        notice += f"{want_note}\n"
    await bot.send(
        f"{notice}📥 开始拉取「{role_name}」：目标 {want} 张，小站共 {hit['count']} 张（已经下过的会自动跳过），请稍候…"
    )
    await _fetch_by_emojis(bot, role_name, character=role_name, want=want, total_hint=hit["count"])


@mcbq_admin_sv.on_command(
    ("拉取画师", "按画师拉取"),
    to_ai="从呜哇小站按画师拉取表情到本地并重建索引（仅主人可用）",
)
async def cmd_fetch_artist(bot: Bot, ev: Event) -> None:
    raw = ev.text.strip()
    if not raw:
        await bot.send("请提供画师名（可用 bq画师列表 查看），例如：bq拉取画师 腐朽的书 30")
        return

    artists = await site_api.list_artists(limit=100)
    names = [a["name"] for a in artists]
    artist = ""
    rest = ""
    # 画师名可能带空格（如 MIX CRAFT），按已知名字最长前缀切，避免只取第一个词
    for name in sorted(names, key=len, reverse=True):
        stripped = _strip_prefix(raw, name)
        if stripped is not None:
            artist = name
            rest = stripped
            break

    if not artist:
        artist = raw
        tail = artist.split()[-1]
        if tail.isdigit() or tail in ("全部", "所有", "all", "ALL"):
            artist = artist.rsplit(None, 1)[0]

    want_token: str | None = None
    character = ""
    tokens = rest.split()
    if tokens:
        last = tokens[-1]
        if last.isdigit() or last in ("全部", "所有", "all", "ALL"):
            want_token = last
            tokens = tokens[:-1]
        if tokens:
            character = " ".join(tokens)

    hit = next((a for a in artists if a["name"] == artist), None)
    if hit is None:
        similar = _similar_names(artist, names)
        if similar:
            await bot.send(
                f"小站上没有叫「{artist}」的画师。你是不是想找：{'、'.join(similar)}？\n"
                f"可用 bq拉取画师 {similar[0]} 30 再试（bq画师列表 可看全部）。"
            )
            return
        near = "、".join(names[:10])
        await bot.send(f"小站上没有叫「{artist}」的画师。部分画师：{near}（可用 bq画师列表 看全部）")
        return

    if character:
        chars = await site_api.search_characters(character, limit=5)
        char_hit = next((c for c in chars if c["name"] == character), chars[0] if chars else None)
        if char_hit is None:
            await bot.send(
                f"小站上找不到角色「{character}」（画师 {hit['name']} 名下），"
                f"可用 bq网站搜索 {character} 看看。"
            )
            return
        char_name = char_hit["name"]
        want, want_note = _parse_fetch_want(want_token, hit["count"])
        notice = f"{want_note}\n" if want_note else ""
        label = f"{hit['name']} 画的 {char_name}"
        await bot.send(f"{notice}📥 开始拉取「{label}」：目标 {want} 张（已经下过的会自动跳过），请稍候…")
        await _fetch_by_emojis(bot, label, character=char_name, artist=hit["name"], want=want)
        return

    want, want_note = _parse_fetch_want(want_token, hit["count"])
    notice = f"{want_note}\n" if want_note else ""
    await bot.send(
        f"{notice}📥 开始按画师拉取「{hit['name']}」：目标 {want} 张，"
        f"小站共 {hit['count']} 张（已经下过的会自动跳过），请稍候…"
    )
    await _fetch_by_emojis(bot, hit["name"], artist=hit["name"], want=want, total_hint=hit["count"])


def _norm_artist(name: str) -> str:
    """画师名归一化：去掉空白与符号再小写，站点的「春也Huruya」才能对上本地「春也haruya」。"""
    return re.sub(r"[\s\-_·&.]+", "", name).casefold()


def _local_artist_counts(index: Index) -> dict[str, int]:
    """本地每位画师有多少张。"""
    counts: dict[str, int] = {}
    for artist, chars in index.items():
        counts[artist] = sum(len(pics) for subs in chars.values() for pics in subs.values())
    return counts


def _common_prefix_len(a: str, b: str) -> int:
    limit = min(len(a), len(b))
    index = 0
    while index < limit and a[index] == b[index]:
        index += 1
    return index


def _match_local_artist(site_name: str, local: dict[str, int]) -> int:
    """把站点画师名对到本地已有张数。

    两侧名字对不齐是常态（站点「春也Huruya」对本地「春也haruya」、「嗷懒叽」对
    「嗷懒叽oranJ」、「猫屋敷梨梨&春也Haruya」对「猫屋敷梨梨」），所以依次尝试：
    精确 -> 归一化相等 -> 互相包含 -> 公共前缀 >= 2。名字短于 2 字不参与模糊匹配。
    """
    if site_name in local:
        return local[site_name]
    needle = _norm_artist(site_name)
    if len(needle) < 2:
        return 0
    total = 0
    for artist, count in local.items():
        key = _norm_artist(artist)
        if len(key) < 2:
            continue
        if key == needle or needle in key or key in needle or _common_prefix_len(key, needle) >= 2:
            total += count
    return total


@mcbq_sv.on_command(("画师榜", "小站画师"), to_ai="查看呜哇小站上的画师榜图")
async def cmd_artist_list(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return

    artists = await site_api.list_artists(limit=100)
    if not artists:
        await bot.send("暂时取不到小站画师列表，稍后再试。")
        return

    index = await load_index()
    local = _local_artist_counts(index)
    counts = {item["name"]: _match_local_artist(item["name"], local) for item in artists}
    ordered = sorted(artists, key=lambda a: a["count"], reverse=True)
    image = await render_site_artists(ordered, counts)
    await bot.send(MessageSegment.image(image))


async def _search_site_packs(key: str) -> list[site_api.SitePack]:
    """按 slug / 标题找包，精确命中的排最前，返回全部候选供用户选择。

    站点 packs 支持 q 参数（标题子串），不再全站翻页猜；q 落空时兜底扫一遍全站。
    """
    needle = key.strip()
    if not needle:
        return []
    lowered = needle.lower()

    def rank(pack: site_api.SitePack) -> tuple[int, int]:
        slug = pack["slug"].lower()
        title = pack["title"].strip().lower()
        if slug == lowered or title == lowered:
            return (0, 0)
        return (1, -pack["count"])

    packs = await site_api.search_packs(needle, limit=50)
    if packs:
        return sorted(packs, key=rank)
    for page in range(1, 6):
        batch = await site_api.list_packs(page=page, size=100)
        if not batch:
            break
        hits = [p for p in batch if lowered in p["slug"].lower() or lowered in p["title"].strip().lower()]
        if hits:
            return sorted(hits, key=rank)
    return []


async def _pack_miss_hint(key: str) -> str:
    """没搜到包时尽量给有用的线索：相近角色 + 该角色名下的包。"""
    chars = await site_api.search_characters(key, limit=5)
    if not chars:
        similar = await _fuzzy_character_names(key)
        if similar:
            hint = "、".join(similar)
            return f"没有找到表情包「{key}」。你是不是想搜：{hint}？\n可先用 bq网站搜索 {similar[0]} 看看。"
        return f"没有找到表情包「{key}」，可先用 bq网站搜索 {key} 看看包名。"

    lines = [f"没有找到标题含「{key}」的表情包，但小站有这个角色："]
    for char in chars[:3]:
        lines.append(f"  {char['name']}：{char['count']} 张 · {char['packCount']} 个包")
    packs = await site_api.list_packs_by_character(chars[0]["name"], limit=10)
    if packs:
        lines.append("\n该角色的表情包：")
        for pack in packs[:6]:
            lines.append(f"  {pack['title'].strip()}（{pack['count']} 张）\n    slug: {pack['slug']}")
    slug_hint = packs[0]["slug"] if packs else "<包名或 slug>"
    lines.append(f"\n拉取：bq拉取表情包 {slug_hint}，或 bq拉取角色 {chars[0]['name']} 30")
    return "\n".join(lines)


async def _pick_pack(bot: Bot, candidates: list[site_api.SitePack]) -> site_api.SitePack | None:
    """多个包时列出来让用户回复编号或 slug，避免默认只拉最大的那个。"""
    if len(candidates) == 1:
        return candidates[0]

    shown = min(len(candidates), 10)
    if len(candidates) > shown:
        first_line = (
            f"找到 {len(candidates)} 个表情包（仅列出前 {shown} 个，其余可直接发 slug），"
            "回复编号选择要拉取的："
        )
    else:
        first_line = f"找到 {len(candidates)} 个表情包，回复编号选择要拉取的："
    lines = [first_line]
    for index, pack in enumerate(candidates[:shown], start=1):
        artist = "/".join(pack["artists"][:2]) or "官方转发"
        lines.append(f"{index}. {pack['title'].strip()}（{pack['count']} 张 · {artist}）")
        lines.append(f"   slug: {pack['slug']}")
    lines.append("\n也可以直接发：bq拉取表情包 <slug> <张数>")
    await bot.send("\n".join(lines))

    resp = await bot.receive_resp("请回复要拉取的表情包编号，例如：1", timeout=45)
    if resp is None:
        await bot.send("已超时，重新发送命令即可。")
        return None
    answer = resp.text.strip()
    for pack in candidates:
        if pack["slug"] == answer:
            return pack
    picked = _parse_emotion_choice(answer, shown)
    if picked is None:
        await bot.send(f"没看懂「{answer or '空消息'}」，请回复 1 ~ {shown}，或直接发 slug。")
        return None
    return candidates[picked]


@mcbq_admin_sv.on_command(
    ("拉取表情包", "拉取包", "小站拉包"),
    to_ai="从呜哇小站按指定表情包拉取表情到本地（仅主人可用）",
)
async def cmd_fetch_pack(bot: Bot, ev: Event) -> None:
    tokens = ev.text.strip().split()
    if not tokens:
        await bot.send("请提供包名或 slug，例如：bq拉取表情包 露希尔")
        return

    key = " ".join(tokens)
    want: int | None = None
    if len(tokens) > 1 and tokens[-1].isdigit():
        key = " ".join(tokens[:-1])
        want = max(int(tokens[-1]), 1)

    candidates = await _search_site_packs(key)
    if not candidates:
        await bot.send(await _pack_miss_hint(key))
        return

    hit = await _pick_pack(bot, candidates)
    if hit is None:
        return

    total = hit["count"]
    # 省略张数=整包拉完：用户既然选了包，就应该一次拉全（包一般几百张）
    target = min(want, total) if want is not None else total
    if target <= 0:
        await bot.send(f"表情包「{hit['title'].strip()}」没有可拉取的图片。")
        return

    role_hint = "/".join(hit["characters"][:3]) or "各角色"
    extra = f"，拉完本地还差 {total - target} 张，再发一次会接着往下拉" if target < total else ""
    await bot.send(
        f"📥 开始拉取表情包「{hit['title'].strip()}」：共 {total} 张，本次拉取 {target} 张"
        f"{extra}\n涉及 {role_hint}，已下过的会自动跳过，请稍候…"
    )
    await _fetch_by_emojis(bot, hit["title"].strip(), pack=hit["slug"], want=target, total_hint=total)


def _parse_burst_args(command: str, raw_text: str) -> tuple[int, str]:
    """解析连发数量（1-5）与查询关键词。"""
    default_count = 5 if command in ("五连", "来五张") else 3

    text = raw_text.strip()
    if not text:
        return default_count, ""

    m_head = re.match(r"^(\d+)\s*张?\s*(.*)$", text)
    if m_head:
        num = int(m_head.group(1))
        kw = m_head.group(2).strip()
        return min(max(num, 1), 5), kw

    m_tail = re.match(r"^(.*?)\s+(\d+)\s*张?$", text)
    if m_tail:
        kw = m_tail.group(1).strip()
        num = int(m_tail.group(2))
        return min(max(num, 1), 5), kw

    return default_count, text


async def _send_burst_items(bot: Bot, items: list[PicEntry | ApiPic]) -> None:
    """连发表情统一发送器：支持合并转发聊天记录与平滑降级。"""
    if not items:
        return

    # 若有多张图且开启了合并转发配置，优先合成聊天记录转发节点
    if len(items) > 1 and get_bool("mcbq_burst_forward"):
        node_elements: list[Message] = []
        node_roles: list[str] = []
        for item in items:
            if "file" in item:
                full_path = BQ_ROOT / item["file"]
                if not full_path.exists():
                    continue
                artist = item.get("_artist", "")
                if item.get("source") == "api" or artist == "API":
                    node_elements.append(MessageSegment.image(full_path))
                else:
                    char = item.get("_char", "未知角色")
                    emotion = item.get("emotion", "")
                    node_elements.append(MessageSegment.text(f"【{artist}】{char} · {emotion}"))
                    node_elements.append(MessageSegment.image(full_path))
                node_roles.append(_char_of(item))
            else:
                saved_path = item.get("saved_path", "")
                if saved_path and Path(saved_path).exists():
                    node_elements.append(MessageSegment.image(Path(saved_path)))
                    node_roles.append(item["role"])
                else:
                    temp_path = new_cache_path("api", item["suffix"])
                    if await download_to_url(item["url"], temp_path):
                        node_elements.append(MessageSegment.image(temp_path))
                        node_roles.append(item["role"])

        if node_elements:
            try:
                await bot.send(MessageSegment.node(node_elements))
                for role in node_roles:
                    await record_role(role)
                return
            except (OSError, RuntimeError) as e:
                logger.warning(f"[MingChaoBQ·连发] 合并转发失败，降级为单发: {e}")

    # 降级或未开启合并转发：逐张单发
    for item in items:
        if "file" in item:
            await _send_pic(bot, item)
        else:
            await _send_from_api(bot, item)
        await asyncio.sleep(0.3)


@mcbq_sv.on_command(("连发", "三连", "五连", "来三张", "来五张"), to_ai="连发多张鸣潮表情包（1-5张）")
async def cmd_burst(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return

    # 以「列表」结尾的交给 on_suffix「列表」处理，否则同一条消息会回两遍
    if ev.text.strip().endswith("列表"):
        return

    count, keyword = _parse_burst_args(ev.command, ev.text)
    index = await load_index()

    matched_chars: list[str] = []
    if not keyword:
        candidates = _collect_all_pics(index)
    else:
        matched_chars = _match_chars(index, keyword)
        matched_artists = _match_artists(index, keyword)
        matched_emotions = _match_emotions(index, keyword, fuzzy=False)
        matched_emotions_fuzzy = matched_emotions or _match_emotions(index, keyword, fuzzy=True)

        candidates = []
        for p_list in (
            [pic for c in matched_chars for pic in _collect_all_pics(index, char=c)],
            [pic for a in matched_artists for pic in _collect_all_pics(index, artist=a)],
            matched_emotions,
            matched_emotions_fuzzy,
        ):
            if p_list:
                candidates = p_list
                break

        if not candidates:
            fuzzy_chars = _match_chars_fuzzy(index, keyword)
            if fuzzy_chars:
                candidates = [pic for c in fuzzy_chars for pic in _collect_all_pics(index, char=c)]

    # 连发优先 API：先按张数向 API 要，拿不满（关闭或失败）再用本地补差额
    role_param = matched_chars[0] if matched_chars else keyword
    items: list[PicEntry | ApiPic] = []
    if get_bool("mcbq_api_enable"):
        for _ in range(count):
            data = await _try_api(role=role_param)
            if data is None:
                break
            items.append(data)

    if len(items) < count and candidates:
        need = count - len(items)
        items.extend(random.sample(candidates, min(need, len(candidates))))

    if not items:
        if keyword:
            await bot.send(f"没有找到「{keyword}」相关的画师、角色或表情。发送 bq列表 查看全部。")
        else:
            await bot.send("表情包库是空的，请先运行 bq更新索引。")
        return

    await _send_burst_items(bot, items)


@mcbq_sv.on_command(("本地表情", "本地来一张"), to_ai="只从本地表情库随机发一张（跳过 API），可跟关键词")
async def cmd_local(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return

    keyword = _take_keyword(ev)
    if keyword is None:
        return

    index = await load_index()

    if not keyword:
        pics = _collect_all_pics(index)
        if not pics:
            await bot.send("本地表情包库是空的，请先运行 bq更新索引。")
            return
        await _send_pic(bot, random.choice(pics))
        return

    matched_chars = _match_chars(index, keyword)
    matched_artists = _match_artists(index, keyword)
    matched_emotions = _match_emotions(index, keyword, fuzzy=False)
    matched_emotions_fuzzy = matched_emotions or _match_emotions(index, keyword, fuzzy=True)
    pair = _match_artist_char(index, keyword)

    # 与 bq随机表情 一致：本命令只负责随机，要列表请用 bqXX列表
    for pics in (
        pair[2] if pair else [],
        [pic for c in matched_chars for pic in _collect_all_pics(index, char=c)],
        [pic for a in matched_artists for pic in _collect_all_pics(index, artist=a)],
        matched_emotions,
        matched_emotions_fuzzy,
    ):
        if pics:
            await _send_pic(bot, random.choice(pics))
            return

    await bot.send(f"本地没有找到「{keyword}」相关的画师、角色或表情。")


@mcbq_sv.on_command(("设置戳一戳角色", "戳一戳角色"), to_ai="设置本群戳一戳固定发送的角色，需权限")
async def set_poke_role(bot: Bot, ev: Event) -> None:
    if not is_group_allowed(ev.group_id):
        return
    if not ev.group_id:
        await bot.send("该命令只能在群聊里使用。")
        return

    min_pm = get_int("mcbq_poke_set_pm", 3)
    if ev.user_pm > min_pm:
        await bot.send(f"权限不足，本命令需要权限等级 ≤ {min_pm}。")
        return

    role = ev.text.strip()
    if not role:
        await bot.send("用法：bq设置戳一戳角色 角色名\n随机：bq设置戳一戳角色 随机")
        return
    if role == "随机":
        set_group_role(ev.group_id, "")
        await bot.send("已恢复本群的戳一戳为随机表情。")
        return

    resolved = _resolve_char_name(role)
    if resolved not in _all_char_names(await load_index()):
        await bot.send(f"本地没有角色「{role}」，请确认角色名是否正确。")
        return
    set_group_role(ev.group_id, resolved)
    await bot.send(f"已设置本群戳一戳表情为「{resolved}」。")


# ==================== 管理命令 ====================


async def _expand_block_words(word: str) -> list[str]:
    """关键词命中的包 slug：random 接口只给 slug，中文标题在随机那条路上匹配不上。"""
    needle = word.casefold()
    slugs: list[str] = []
    page = 1
    while page <= 8:
        packs = await site_api.list_packs(page=page, size=100)
        if not packs:
            break
        for pack in packs:
            if needle in pack["title"].casefold() or needle in pack["slug"].casefold():
                if pack["slug"] not in slugs:
                    slugs.append(pack["slug"])
        if len(packs) < 100:
            break
        page += 1
    return slugs


@mcbq_admin_sv.on_command(("屏蔽表情", "屏蔽词"), to_ai="按关键词屏蔽网站表情（仅主人可用）")
async def cmd_block_add(bot: Bot, ev: Event) -> None:
    word = ev.text.strip()
    if not word:
        await bot.send("请提供要屏蔽的关键词，例如：bq屏蔽表情 加载中")
        return

    words = get_str_list("mcbq_block_list")
    slugs = await _expand_block_words(word)
    known = {item.strip().casefold() for item in words}
    missing = [slug for slug in slugs if slug.casefold() not in known]
    already = word.casefold() in known
    if already and not missing:
        await bot.send(f"「{word}」已经在屏蔽列表里了。")
        return

    merged = [*words]
    if not already:
        merged.append(word)
        known.add(word.casefold())
    merged.extend(missing)
    if not set_config("mcbq_block_list", merged):
        await bot.send("写入配置失败，请稍后再试。")
        return
    if already:
        await bot.send(f"「{word}」此前只按文字匹配，已补上 {len(missing)} 个表情包 slug，随机也会跳过了。")
        return
    note = f"\n命中 {len(slugs)} 个表情包，已一并按 slug 屏蔽（随机接口只认 slug）。" if slugs else ""
    await bot.send(f"已屏蔽含「{word}」的网站表情。{note}\n本地已有的不受影响。")


@mcbq_admin_sv.on_command(("解除屏蔽", "取消屏蔽"), to_ai="解除某个表情屏蔽词（仅主人可用）")
async def cmd_block_remove(bot: Bot, ev: Event) -> None:
    word = ev.text.strip()
    if not word:
        await bot.send("请提供要解除的关键词，例如：bq解除屏蔽 加载中")
        return

    words = get_str_list("mcbq_block_list")
    slugs = await _expand_block_words(word)
    drop = {word.strip().casefold()} | {slug.casefold() for slug in slugs}
    kept = [item for item in words if item.strip().casefold() not in drop]
    if len(kept) == len(words):
        await bot.send(f"屏蔽列表里没有「{word}」。")
        return
    if not set_config("mcbq_block_list", kept):
        await bot.send("写入配置失败，请稍后再试。")
        return
    await bot.send(f"已解除对「{word}」的屏蔽。")


@mcbq_admin_sv.on_command(("查看屏蔽", "屏蔽清单"), to_ai="查看当前的屏蔽词（仅主人可用）")
async def cmd_block_show(bot: Bot, ev: Event) -> None:
    words = get_str_list("mcbq_block_list")
    if not words:
        await bot.send("还没有屏蔽任何网站表情。用 bq屏蔽表情 <关键词> 添加。")
        return
    lines = [f"🚫 已屏蔽 {len(words)} 个关键词："]
    lines.extend(f"  {item}" for item in words)
    lines.append("\n解除：bq解除屏蔽 <关键词>")
    await bot.send("\n".join(lines))


@mcbq_admin_sv.on_command(("更新索引", "刷新图库", "重扫表情"), to_ai="重新扫描表情包目录并生成索引（仅主人可用）")
async def update_index(bot: Bot, ev: Event) -> None:
    # 首次使用：图库是空的，先把内置表情包拉下来，否则扫出来是 0 张
    if need_install() and get_bool("mcbq_builtin_auto_fetch"):
        await bot.send("📦 正在下载内置表情包（约 143MB），首次使用会慢一些，请稍候…")
        _, note = await ensure_pack()
        if note:
            await bot.send(note)

    # 顺手清掉下载中断留下的临时文件
    removed = await to_thread(clean_tmp_files)(BQ_ROOT)
    if removed:
        logger.info(f"[MingChaoBQ·索引] 清理 {removed} 个下载残留临时文件")

    try:
        index = await rebuild_index()
    except OSError as e:
        await bot.send(f"❌ 索引生成失败：{e}")
        return

    total = count_pics(index)
    await bot.send(f"✅ 索引更新完成！共扫描到 {total} 张表情包。")


@mcbq_admin_sv.on_command(
    ("下载表情包", "下载内置表情", "重装内置表情"),
    to_ai="下载内置表情包素材并重建索引（仅主人可用）",
)
async def download_builtin_pack(bot: Bot, ev: Event) -> None:
    await bot.send("📦 开始下载内置表情包（约 143MB），请稍候…")
    installed, note = await ensure_pack(force=True)
    await bot.send(note or "📦 内置表情包已是最新。")
    if not installed:
        return

    try:
        index = await rebuild_index()
    except OSError as e:
        await bot.send(f"❌ 索引生成失败：{e}")
        return
    await bot.send(f"✅ 索引已更新，共 {count_pics(index)} 张表情包。")


@mcbq_admin_sv.on_command(("开启戳一戳", "打开戳一戳"), to_ai="开启戳一戳触发随机表情功能")
async def enable_poke(bot: Bot, ev: Event) -> None:
    set_config("mcbq_poke_enable", True)
    await bot.send("✅ 戳一戳随机表情功能已【开启】。")


@mcbq_admin_sv.on_command(("关闭戳一戳", "关掉戳一戳"), to_ai="关闭戳一戳触发随机表情功能")
async def disable_poke(bot: Bot, ev: Event) -> None:
    set_config("mcbq_poke_enable", False)
    await bot.send("✅ 戳一戳随机表情功能已【关闭】。")


def _detect_image_suffix(data: bytes) -> str:
    """根据文件魔数推断常见图片格式后缀。"""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"GIF8"):
        return ".gif"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".png"


def _unique_stem(directory: Path, stem: str, ext: str) -> str:
    """同名文件已存在时补序号，避免自动生成的名字把上一张悄悄覆盖掉。"""
    if not (directory / f"{stem}{ext}").exists():
        return stem
    seq = 2
    while (directory / f"{stem}_{seq}{ext}").exists():
        seq += 1
    return f"{stem}_{seq}"


async def _extract_image_bytes(bot: Bot, ev: Event) -> bytes | None:
    """从当前事件或交互等待中提取图片字节。"""
    imgs: list[bytes] = []
    if ev.image:
        b = await change_ev_image_to_bytes(ev.image)
        if isinstance(b, bytes):
            imgs.append(b)
        elif isinstance(b, list):
            imgs.extend(b)
    if not imgs:
        for msg in ev.content:
            if msg.type == "image" and msg.data:
                b = await change_ev_image_to_bytes(msg.data)
                if isinstance(b, bytes):
                    imgs.append(b)
                elif isinstance(b, list):
                    imgs.extend(b)

    if imgs:
        return imgs[0]

    resp = await bot.receive_resp("请发送要添加的表情图片（30秒内有效）：", timeout=30)
    if resp is None:
        return None
    if resp.image:
        b = await change_ev_image_to_bytes(resp.image)
        if isinstance(b, bytes):
            return b
        elif isinstance(b, list) and b:
            return b[0]
    for msg in resp.content:
        if msg.type == "image" and msg.data:
            b = await change_ev_image_to_bytes(msg.data)
            if isinstance(b, bytes):
                return b
            elif isinstance(b, list) and b:
                return b[0]
    return None


def _norm_name(name: str) -> str:
    """压掉所有空白并统一大小写，用来跟本地已有目录名比对。"""
    return re.sub(r"\s+", "", name).casefold()


def _lookup_local(name: str, candidates: list[str]) -> tuple[str, list[str]]:
    """在本地名字里找 name：先精确（忽略大小写与空格），再模糊包含。

    返回 (唯一确定的本地名, 待用户选择的候选)；两者互斥，已确定时候选为空。
    """
    target = _norm_name(name)
    if not target:
        return "", []
    exact = [item for item in candidates if _norm_name(item) == target]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return "", exact
    fuzzy = [item for item in candidates if target in _norm_name(item) or _norm_name(item) in target]
    if len(fuzzy) == 1:
        return fuzzy[0], []
    return "", fuzzy


class AddPicPlan(TypedDict):
    artist: str
    role: str
    emotion: str
    artist_choices: list[str]
    role_choices: list[str]
    artist_local: bool
    role_local: bool


# 显式标注写法：画师:名字 / 角色:名字 / 表情:名字（中英文都认）
_LABEL_ALIASES = {
    "画师": "artist",
    "作者": "artist",
    "artist": "artist",
    "角色": "role",
    "char": "role",
    "role": "role",
    "表情": "emotion",
    "表情名": "emotion",
    "emotion": "emotion",
}
_LABEL_RE = re.compile(
    r"(?:^|\s)(画师|作者|角色|char|role|表情名|表情|artist|emotion)[:：]\s*"
    r"(.*?)(?=\s*(?:画师|作者|角色|char|role|表情名|表情|artist|emotion)[:：]|$)",
    re.IGNORECASE | re.DOTALL,
)


def _parse_labeled_tokens(raw_text: str) -> tuple[str, str, str] | None:
    """解析「画师:X」这类显式标注；一个标注都没有时返回 None 走自动分层。

    按整串扫而不是按空格切词：画师名本身可能带空格（如 MIX CRAFT）。
    """
    found: dict[str, list[str]] = {"artist": [], "role": [], "emotion": []}
    matched = False
    for match in _LABEL_RE.finditer(raw_text):
        matched = True
        value = match.group(2).strip()
        if value:
            found[_LABEL_ALIASES[match.group(1).lower()]].append(value)
    if not matched:
        return None
    return " ".join(found["artist"]), " ".join(found["role"]), " ".join(found["emotion"])


def _strip_prefix(text: str, name: str) -> str | None:
    """text 是否以 name 开头（忽略空白与大小写差异）？是则返回剩余文本。"""
    cursor = 0
    for char in name:
        if char.isspace():
            continue
        while cursor < len(text) and text[cursor].isspace():
            cursor += 1
        if cursor >= len(text) or text[cursor].casefold() != char.casefold():
            return None
        cursor += 1
    return text[cursor:].strip()


def _split_known_prefix(text: str, artists: list[str], chars: list[str]) -> tuple[str, str, str] | None:
    """按本地已知名字切前缀。名字可能含空格（MIX CRAFT），所以长的先试。"""
    for name in sorted(artists, key=len, reverse=True):
        rest = _strip_prefix(text, name)
        if rest is None:
            continue
        if not rest:
            return name, "", ""
        for char in sorted(chars, key=len, reverse=True):
            rest2 = _strip_prefix(rest, char)
            if rest2 is not None:
                return name, char, rest2
        return name, "", rest
    for name in sorted(chars, key=len, reverse=True):
        rest = _strip_prefix(text, name)
        if rest is None:
            continue
        if not rest:
            return "", name, ""
        # 角色写在前面也要能归位：角色 + 画师 + 表情
        for artist in sorted(artists, key=len, reverse=True):
            rest2 = _strip_prefix(rest, artist)
            if rest2 is not None:
                return artist, name, rest2
        return "", name, rest
    return None


def _local_names(index: Index) -> tuple[list[str], list[str]]:
    """本地已有的画师名与角色名（都不含 API 目录与 _default 占位）。"""
    artists = sorted(name for name in index if name != "API")
    chars = sorted(_all_char_names(index))
    return artists, chars


def _plan_add_pic(raw_text: str, index: Index) -> AddPicPlan:
    """把上传参数拆成画师 / 角色 / 表情名三层，缺哪层就留空（空层不建目录）。

    三种写法，优先级从高到低：
    - 显式标注 `画师:捏捏 角色:今汐 表情:比心`：想用本地还没有的画师名时用它，无歧义；
    - 本地已知名字前缀匹配（名字可含空格）：`MIX CRAFT 比心` / `今汐 摸摸头`；
    - 纯参数自动分层兜底：识别不出的词一律当表情名，绝不乱建画师目录。
    画师优先落到本地已有目录（先精确，再忽略大小写/空格，最后模糊包含）。
    """
    artists, chars = _local_names(index)
    tokens = raw_text.strip().split()

    def looks_artist(token: str) -> bool:
        hit, choices = _lookup_local(token, artists)
        return bool(hit or choices)

    def looks_char(token: str) -> bool:
        resolved = _resolve_char_name(token)
        if resolved in chars or token.lower() in _CHAR_PINYIN_MAP:
            return True
        hit, choices = _lookup_local(resolved, chars)
        return bool(hit or choices)

    def build(artist: str, role: str, emotion: str) -> AddPicPlan:
        resolved_role = _resolve_char_name(role) if role else ""
        artist_hit, artist_choices = _lookup_local(artist, artists) if artist else ("", [])
        role_hit, role_choices = _lookup_local(resolved_role, chars) if resolved_role else ("", [])
        return AddPicPlan(
            artist=artist_hit or artist,
            role=role_hit or resolved_role,
            emotion=emotion,
            artist_choices=artist_choices,
            role_choices=role_choices,
            artist_local=bool(artist_hit),
            role_local=bool(role_hit),
        )

    labeled = _parse_labeled_tokens(raw_text)
    if labeled is not None:
        return build(*labeled)

    known = _split_known_prefix(raw_text.strip(), artists, chars)
    if known is not None:
        return build(*known)

    if len(tokens) >= 3:
        first, second, third = tokens[0], tokens[1], " ".join(tokens[2:])
        # 颠倒容错：先角色后画师
        if looks_char(first) and looks_artist(second):
            return build(second, first, third)
        return build(first, second, third)

    if len(tokens) == 2:
        first, second = tokens[0], tokens[1]
        if looks_char(first) and not looks_artist(second):
            return build("", first, second)
        if looks_artist(first) and not looks_char(second):
            return build(first, "", second)
        if looks_artist(first) and looks_char(second):
            return build(first, second, "")
        if not looks_artist(first) and looks_char(second):
            return build("", second, first)
        return build("", first, second)

    if len(tokens) == 1:
        token = tokens[0]
        if looks_artist(token):
            return build(token, "", "")
        if looks_char(token):
            return build("", token, "")
        return build("", "", token)

    return build("", "", "")


async def _confirm_local_name(bot: Bot, kind: str, raw: str, choices: list[str]) -> str | None:
    """模糊匹配到多个本地名字时列出来让用户选；回别的名字就按新名字创建。"""
    shown = choices[:10]
    listing = "\n".join(f"{index}. {name}" for index, name in enumerate(shown, 1))
    more = f"\n（另有 {len(choices) - len(shown)} 个同名项未列出）" if len(choices) > len(shown) else ""
    resp = await bot.receive_resp(
        f"「{raw}」在本地匹配到多个{kind}：\n{listing}{more}\n回复序号选一个，或回复完整名称按新{kind}创建。",
        timeout=30,
    )
    if resp is None:
        return None
    answer = resp.text.strip()
    if not answer:
        return None
    if answer.isdigit():
        picked = int(answer)
        return shown[picked - 1] if 1 <= picked <= len(shown) else None
    # 回别的名字就按原文返回，由命令层拿完整本地名单再匹配一次
    return answer


@mcbq_sv.on_command(
    (
        "添加表情",
        "导入表情",
        "上传表情",
        "传表情",
        "加表情",
        "鸣潮添加表情",
        "添加鸣潮表情",
        "上传鸣潮表情",
        "传鸣潮表情",
    ),
    to_ai="添加表情包到本地表情库（权限由 mcbq_upload_pm 控制）",
)
async def cmd_add_pic(bot: Bot, ev: Event) -> None:
    required_pm = get_int("mcbq_upload_pm", 0)
    if ev.user_pm > required_pm:
        await bot.send(f"权限不足：添加表情需要权限等级 ≤ {required_pm}（当前 {ev.user_pm}）。")
        return

    index = await load_index()
    plan = _plan_add_pic(ev.text, index)
    artists, chars = _local_names(index)

    if plan["artist_choices"]:
        picked = await _confirm_local_name(bot, "画师", plan["artist"], plan["artist_choices"])
        if picked is None:
            await bot.send("已取消：没有选定画师。")
            return
        # 用户可能回的是本地另一个已有名字，按完整名单重新判定，别误报"新建/命中"
        hit, _ = _lookup_local(picked, artists)
        plan["artist"] = hit or picked
        plan["artist_local"] = bool(hit)
    if plan["role_choices"]:
        picked = await _confirm_local_name(bot, "角色", plan["role"], plan["role_choices"])
        if picked is None:
            await bot.send("已取消：没有选定角色。")
            return
        hit, _ = _lookup_local(picked, chars)
        plan["role"] = hit or picked
        plan["role_local"] = bool(hit)

    artist_clean = safe_name(plan["artist"]) if plan["artist"] else ""
    role_clean = safe_name(plan["role"]) if plan["role"] else ""
    emotion_clean = safe_name(plan["emotion"]) if plan["emotion"] else ""
    for label, raw, cleaned in (("画师", plan["artist"], artist_clean), ("角色", plan["role"], role_clean)):
        if raw and not cleaned:
            await bot.send(f"{label}名包含非法字符，请重新输入。")
            return
    if plan["emotion"] and not emotion_clean:
        await bot.send("表情名包含非法字符，请重新输入。")
        return

    img_bytes = await _extract_image_bytes(bot, ev)
    if not img_bytes:
        await bot.send("未接收到有效的图片文件，添加取消。")
        return

    # 给到哪层就存哪层：只给画师就放画师目录，只给角色时挂到「自定义」下
    if artist_clean and role_clean:
        save_dir = BQ_ROOT / artist_clean / role_clean
    elif artist_clean:
        save_dir = BQ_ROOT / artist_clean
    elif role_clean:
        save_dir = BQ_ROOT / _DEFAULT_ARTIST / role_clean
    else:
        save_dir = BQ_ROOT / _DEFAULT_ARTIST / _DEFAULT_ROLE

    created_dir = not save_dir.exists()
    save_dir.mkdir(parents=True, exist_ok=True)

    ext = _detect_image_suffix(img_bytes)
    if not emotion_clean:
        emotion_clean = _unique_stem(save_dir, f"表情_{int(time.time()) % 10000}", ext)
    target_file = save_dir / f"{emotion_clean}{ext}"
    overwrote = target_file.exists()

    async with aiofiles.open(target_file, "wb") as f:
        await f.write(img_bytes)

    try:
        await rebuild_index()
    except OSError as e:
        logger.warning(f"[MingChaoBQ·导入] 重建索引异常: {e}")

    artist_show = plan["artist"] or _DEFAULT_ARTIST
    role_show = plan["role"] or _DEFAULT_ROLE
    matched = [
        f"{kind}「{name}」用了本地已有目录"
        for kind, name, local in (
            ("画师", plan["artist"], plan["artist_local"]),
            ("角色", plan["role"], plan["role_local"]),
        )
        if name and local
    ]
    created = []
    if created_dir and artist_clean and not role_clean:
        created.append(f"新建画师目录「{artist_show}」")
    elif created_dir and not artist_clean and role_clean:
        created.append(f"在「{_DEFAULT_ARTIST}」下新建角色目录「{role_show}」")
    elif created_dir and artist_clean and role_clean:
        created.append(f"新建目录「{artist_show}/{role_show}」")
    tips = "；".join(matched + created)
    if overwrote:
        tips = f"{tips}；覆盖了同名文件" if tips else "覆盖了同名文件"
    await bot.send(
        f"✅ 已添加：【{artist_show}】{role_show} · {target_file.stem}\n"
        f"位置：{target_file.relative_to(BQ_ROOT).as_posix()}" + (f"\n{tips}" if tips else "")
    )


# ==================== AI Core 意图路由工具 ====================


@ai_tools(
    category="common",
    capability_domain="鸣潮表情包",
    covers=["鸣潮表情包", "鸣潮表情", "发鸣潮表情", "鸣潮梗图", "库街区表情"],
    aliases=["鸣潮·发送表情包"],
    brief="发送鸣潮（Wuthering Waves）角色表情包或梗图",
)
async def send_mingchao_meme(
    ev: Event,
    bot: Bot,
    character_or_keyword: str = "",
) -> str:
    """
    发送一张鸣潮（Wuthering Waves）角色的表情包或梗图。

    当用户想要看鸣潮相关表情、梗图或提到特定鸣潮角色（如今汐、长离、守岸人、椿、相里要等）的表情时调用此工具。

    Args:
        ev: 消息事件（框架自动注入）
        bot: 机器人实例（框架自动注入）
        character_or_keyword: 鸣潮角色名、画师名或表情关键词（如"今汐"、"长离"、"比心"、"摸摸头"），可为空。

    Returns:
        发送结果描述
    """
    if not is_group_allowed(ev.group_id):
        return "当前群聊未启用鸣潮表情包功能"

    keyword = character_or_keyword.strip()
    index = await load_index()

    if not keyword:
        data = await _try_api()
        if data is not None:
            await _send_from_api(bot, data)
            return "已发送一张随机鸣潮表情包"
        pics = _collect_all_pics(index)
        if not pics:
            return "表情包库是空的"
        await _send_pic(bot, random.choice(pics))
        return "已发送一张随机鸣潮表情包"

    matched_chars = _match_chars(index, keyword)
    matched_artists = _match_artists(index, keyword)
    matched_emotions = _match_emotions(index, keyword, fuzzy=False)
    matched_emotions_fuzzy = matched_emotions or _match_emotions(index, keyword, fuzzy=True)

    if matched_chars or (not matched_artists and not matched_emotions_fuzzy):
        role_param = matched_chars[0] if matched_chars else keyword
        data = await _try_api(role=role_param)
        if data is not None:
            await _send_from_api(bot, data)
            return f"已发送鸣潮角色「{role_param}」的表情包"

    for pics in (
        [pic for c in matched_chars for pic in _collect_all_pics(index, char=c)],
        [pic for a in matched_artists for pic in _collect_all_pics(index, artist=a)],
        matched_emotions,
        matched_emotions_fuzzy,
    ):
        if pics:
            pic = random.choice(pics)
            await _send_pic(bot, pic)
            return f"已发送鸣潮「{pic.get('emotion', keyword)}」表情包"

    return f"未找到与「{keyword}」相关的鸣潮表情包"
