"""视频号资讯卡片的选题：从 AIHOT 拉候选 → 台账判重 → 让 agy 按标准挑题。

文字模型一律走 studio.card_llm.agy_json（Operator 2026-09-30 定：codex 只出图）。

候选来源（匿名公开 API，无需 key；外网走环境变量 HTTPS_PROXY）：
    GET https://aihot.news/api/v1/hot-topics                 热点 Top10，含 rank 与 links.story
    GET https://aihot.news/api/v1/stories/{publicId}         事件时间线（多来源链接 + 摘要）
    GET https://aihot.news/api/v1/items?mode=selected&window=24h&limit=50   精选流
publicId 只取自 hot-topics 的 links.story，不猜。

统一候选字段：
    key            稳定去重键：热榜条目取 story publicId，其余取 aihot id
    aihot_id       AIHOT 条目 id
    aihot_ids      同一事件下所有已知 aihot id（热榜代表条目 + 事件里各来源条目 + 精选流里并入的条目），
                   台账判重按它相交即算同一事件
    title          中文标题
    original_title 原文标题（只有精选流里的同一条目才有，否则为空串）
    summary        摘要（热榜条目用事件综述 digest，其余用条目摘要）
    source_name    来源名
    url            links.original
    related_urls   同事件其他来源的原始链接，最多 5 个（一手来源在前）
    published_at   ISO 时间串
    category       精选流里的分类，没有则空串
    score          精选流里的评分，没有则 0
    hot_rank       热榜名次 1..10，不在热榜为 None

台账 experiments/shipinhao-card/ledger.json：
    [{key, aihot_id, title, slug, dir, status, created_at(isoformat)}]
判重：key 或 aihot_id 相同，或中文标题 difflib 比率 ≥ 0.6。status=failed 的记录不算「已做」，下次可重挑。

用法：
    python3 -m studio.card_topics fetch [--json]
    python3 -m studio.card_topics pick --n 5 [--json]
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from studio.card_llm import LLMError, agy_json

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_LEDGER = os.path.join(REPO_ROOT, "experiments", "shipinhao-card", "ledger.json")

API = "https://aihot.news/api/v1"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36")
MAX_RELATED = 5
SUMMARY_MAX = 600           # 存进候选的摘要上限
PROMPT_SUMMARY_MAX = 150    # 给 agy 看的每条摘要上限
TITLE_SIM_THRESHOLD = 0.6   # 台账判重：中文标题相似度阈值
SLUG_MAX = 40
# 关联链接里不收的站点：视频/短视频/社交平台的页面截不出可用的图文素材，白占 5 个名额
_SKIP_HOSTS = ("youtube.com", "youtu.be", "tiktok.com", "instagram.com", "facebook.com",
               "bilibili.com", "douyin.com")
_STORY_RE = re.compile(r"/story/([0-9a-fA-F-]{36})")
_SLUG_OK = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
_LEDGER_LOCK = threading.Lock()


class TopicsError(RuntimeError):
    pass


def _warn(msg: str) -> None:
    print(f"[card_topics] {msg}", file=sys.stderr)


# ---------------------------------------------------------------- 网络与 URL

def _get_json(url: str, timeout: int = 30, retries: int = 2) -> Any:
    """GET 一个 JSON 接口（urllib 自动读 HTTPS_PROXY），失败重试 retries 次后抛 TopicsError。"""
    last: Any = None
    for i in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as e:
            last = e
            if i < retries:
                time.sleep(1.5 * (i + 1))
    raise TopicsError(f"请求失败 {url}：{last}")


def _norm_url(url: str) -> str:
    """URL 归一化后做去重/匹配：小写域名、去 www.、twitter.com 并入 x.com、去片段、去 utm_ 参数和结尾斜杠。"""
    try:
        p = urlsplit(url.strip())
    except ValueError:
        return url.strip()
    host = p.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    if host in ("twitter.com", "mobile.twitter.com"):
        host = "x.com"
    q = urlencode([(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith("utm_")])
    return urlunsplit((p.scheme.lower(), host, p.path.rstrip("/"), q, ""))


def _story_id(hot_item: dict) -> Optional[str]:
    m = _STORY_RE.search(((hot_item.get("links") or {}).get("story")) or "")
    return m.group(1).lower() if m else None


def _clip(text: Optional[str], limit: int) -> str:
    t = re.sub(r"\s+", " ", text or "").strip()
    return t if len(t) <= limit else t[:limit].rstrip() + "…"


# ---------------------------------------------------------------- 候选拉取与合并

def _fetch_story(public_id: str) -> Optional[dict]:
    """取事件时间线；失败只告警并返回 None，该热点退化为没有 related_urls。"""
    try:
        return _get_json(f"{API}/stories/{public_id}")["story"]
    except (TopicsError, KeyError, TypeError) as e:
        _warn(f"story {public_id} 取不到，跳过展开：{e}")
        return None


def _related_urls(main_url: str, reports: List[dict], limit: int = MAX_RELATED) -> List[str]:
    """事件里各来源的原始链接，去掉与主链接重复的和视频社交站点。顺序：一手来源(firstParty)在前，
    其次是媒体/官网网页（正文有事实可供写文案），最后是第三方 X 帖（多为转发祝贺）；同档保持时间线顺序。"""
    def rank(r: dict) -> tuple:
        u = (r.get("links") or {}).get("original") or ""
        return (not (r.get("source") or {}).get("firstParty"), _norm_url(u).startswith("https://x.com/"))
    ordered = sorted(reports, key=rank)
    seen = {_norm_url(main_url)} if main_url else set()
    out: List[str] = []
    for r in ordered:
        u = (r.get("links") or {}).get("original") or ""
        if not u:
            continue
        k = _norm_url(u)
        host = urlsplit(k).netloc
        if k in seen or any(host == h or host.endswith("." + h) for h in _SKIP_HOSTS):
            continue
        seen.add(k)
        out.append(u)
        if len(out) >= limit:
            break
    return out


def _hot_candidate(h: dict, story: Optional[dict]) -> Dict[str, Any]:
    """热榜条目 + 事件时间线 → 候选。"""
    reports = (story or {}).get("reports") or []
    own = next((r for r in reports if r.get("id") == h.get("id")), None) or {}
    main_url = (h.get("links") or {}).get("original") or ""
    if not main_url:
        main_url = next(((r.get("links") or {}).get("original") for r in reports
                         if (r.get("links") or {}).get("original")), "") or ""
    ids = [h["id"]] + [r["id"] for r in reports if r.get("id") and r["id"] != h["id"]]
    return {
        "key": _story_id(h) or h["id"],
        "aihot_id": h["id"],
        "aihot_ids": ids,
        "title": h.get("title") or "",
        "original_title": "",
        "summary": _clip((story or {}).get("digest") or own.get("summary"), SUMMARY_MAX),
        "source_name": (h.get("source") or {}).get("name") or "",
        "url": main_url,
        "related_urls": _related_urls(main_url, reports),
        "published_at": own.get("publishedAt") or h.get("latestAt") or "",
        "category": "",
        "score": 0,
        "hot_rank": h.get("rank"),
        "_report_urls": {_norm_url((r.get("links") or {}).get("original") or "")
                         for r in reports if (r.get("links") or {}).get("original")},
    }


def _item_candidate(i: dict) -> Dict[str, Any]:
    return {
        "key": i["id"],
        "aihot_id": i["id"],
        "aihot_ids": [i["id"]],
        "title": i.get("title") or "",
        "original_title": i.get("originalTitle") or "",
        "summary": _clip(i.get("summary"), SUMMARY_MAX),
        "source_name": (i.get("source") or {}).get("name") or "",
        "url": (i.get("links") or {}).get("original") or "",
        "related_urls": [],
        "published_at": i.get("publishedAt") or "",
        "category": i.get("category") or "",
        "score": i.get("score") or 0,
        "hot_rank": None,
    }


def _merge_item_into_hot(hot: Dict[str, Any], i: dict) -> None:
    """精选流条目并入同一事件的热榜候选：补分类/评分；若正是热榜代表条目，再补原文标题和时间。"""
    if i["id"] not in hot["aihot_ids"]:
        hot["aihot_ids"].append(i["id"])
    hot["category"] = hot["category"] or (i.get("category") or "")
    hot["score"] = max(hot["score"], i.get("score") or 0)
    if i["id"] == hot["aihot_id"]:
        hot["original_title"] = i.get("originalTitle") or hot["original_title"]
        hot["published_at"] = i.get("publishedAt") or hot["published_at"]
        if not hot["summary"]:
            hot["summary"] = _clip(i.get("summary"), SUMMARY_MAX)


def fetch_candidates() -> List[dict]:
    """合并热榜（展开事件时间线）与精选流，同一事件合并成一条；热榜在前按名次，其余按评分降序。

    热榜或精选流单边取不到只告警，两边都取不到才抛 TopicsError。
    """
    try:
        hot_items = _get_json(f"{API}/hot-topics").get("items") or []
    except TopicsError as e:
        _warn(f"热榜取不到：{e}")
        hot_items = []
    try:
        items = _get_json(f"{API}/items?mode=selected&window=24h&limit=50").get("items") or []
    except TopicsError as e:
        _warn(f"精选流取不到：{e}")
        items = []
    if not hot_items and not items:
        raise TopicsError("AIHOT 热榜和精选流都取不到")

    story_ids = [_story_id(h) for h in hot_items]
    with ThreadPoolExecutor(max_workers=5) as ex:
        stories = list(ex.map(lambda sid: _fetch_story(sid) if sid else None, story_ids))
    hots = [_hot_candidate(h, s) for h, s in zip(hot_items, stories) if h.get("id")]

    by_id = {aid: c for c in hots for aid in c["aihot_ids"]}
    by_url = {u: c for c in hots for u in c["_report_urls"]}
    others: List[Dict[str, Any]] = []
    for i in items:
        if not i.get("id"):
            continue
        target = by_id.get(i["id"]) or by_url.get(_norm_url((i.get("links") or {}).get("original") or ""))
        if target is not None:
            _merge_item_into_hot(target, i)
        else:
            others.append(_item_candidate(i))

    for c in hots:
        c.pop("_report_urls", None)
    hots.sort(key=lambda c: c["hot_rank"] if c["hot_rank"] is not None else 999)
    others.sort(key=lambda c: (c["score"], c["published_at"]), reverse=True)
    return hots + others


# ---------------------------------------------------------------- 台账

def load_ledger(path: str = DEFAULT_LEDGER) -> List[dict]:
    """读台账；文件不存在返回空表，文件损坏抛 TopicsError（宁可停下也不能当空表覆盖掉）。"""
    path = str(path)
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise TopicsError(f"台账读不出来 {path}：{e}")
    if not isinstance(data, list):
        raise TopicsError(f"台账格式不对（应为 JSON 列表）：{path}")
    return data


def save_ledger(ledger: List[dict], path: str = DEFAULT_LEDGER) -> None:
    """原子写台账（先写临时文件再 os.replace）。"""
    path = str(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(ledger, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def ledger_add(cand: dict, slug: str, dir: str, status: str, error: Optional[str] = None,
               path: str = DEFAULT_LEDGER) -> dict:
    """往台账追加/更新一条（线程安全）：同 key 且同 status 的旧记录被替换，返回写入的记录。"""
    entry: Dict[str, Any] = {
        "key": cand.get("key"), "aihot_id": cand.get("aihot_id"), "title": cand.get("title"),
        "slug": slug, "dir": dir, "status": status,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if error:
        entry["error"] = error
    with _LEDGER_LOCK:
        ledger = [e for e in load_ledger(path)
                  if not (e.get("key") == entry["key"] and e.get("status") == status)]
        ledger.append(entry)
        save_ledger(ledger, path)
    return entry


def _title_norm(title: str) -> str:
    """去掉空白和标点、转小写，只留字母数字汉字，做标题相似度比较。"""
    return re.sub(r"[\W_]+", "", (title or "").lower())


def title_similarity(a: str, b: str) -> float:
    na, nb = _title_norm(a), _title_norm(b)
    if not na or not nb:
        return 0.0
    return difflib.SequenceMatcher(None, na, nb).ratio()


def is_done(cand: dict, ledger: List[dict]) -> bool:
    """候选是否已做过：key / aihot_id 相交，或中文标题 difflib 比率 ≥ 0.6。failed 记录不算已做。"""
    ids = {x for x in [cand.get("key"), cand.get("aihot_id"), *(cand.get("aihot_ids") or [])] if x}
    for e in ledger:
        if e.get("status") == "failed":
            continue
        if ids & {x for x in (e.get("key"), e.get("aihot_id")) if x}:
            return True
        if title_similarity(cand.get("title", ""), e.get("title", "")) >= TITLE_SIM_THRESHOLD:
            return True
    return False


# ---------------------------------------------------------------- 挑题

def _slugify(text: str) -> str:
    """英文小写短横线、≤40 字符；在词边界截断。"""
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    if len(s) > SLUG_MAX:
        s = s[:SLUG_MAX]
        if "-" in s[SLUG_MAX // 2:]:
            s = s[:s.rindex("-")]
        s = s.strip("-")
    return s


def _make_slug(raw: Any, cand: dict, taken: set) -> str:
    """校验 agy 给的 slug，不合格就用原文标题派生，再不行用 key 前缀；保证在 taken 内唯一。"""
    slug = _slugify(raw) if isinstance(raw, str) else ""
    if len(slug) < 3:
        slug = _slugify(cand.get("original_title", ""))
    if len(slug) < 3:
        slug = "topic-" + re.sub(r"[^a-z0-9]", "", str(cand.get("key", "")).lower())[:8]
    base, n = slug, 2
    while slug in taken:
        suffix = f"-{n}"
        slug = base[:SLUG_MAX - len(suffix)].rstrip("-") + suffix
        n += 1
    return slug


def _clean_angle(raw: Any) -> str:
    return _clip(raw if isinstance(raw, str) else "", 80)


def _pick_prompt(pool: List[dict], need: int) -> str:
    lines = []
    for idx, c in enumerate(pool):
        tags = []
        if c.get("hot_rank"):
            tags.append(f"热榜#{c['hot_rank']}")
        if c.get("score"):
            tags.append(f"评分{c['score']}")
        if c.get("category"):
            tags.append(c["category"])
        head = f"[{idx}]" + (f"（{'，'.join(tags)}）" if tags else "")
        lines.append(f"{head} {c['title']} —— {_clip(c.get('summary'), PROMPT_SUMMARY_MAX)}"
                     f" | 来源：{c.get('source_name') or '未知'}")
    return (
        "你是视频号 AI 资讯账号的选题编辑，要把选中的资讯做成 10 秒左右的竖屏资讯卡片"
        "（标题 + 一张截图/配图 + 三条要点）。下面是候选清单，编号在方括号里。\n\n"
        f"请挑出 {need} 条最值得做的，按以下标准（越靠前越重要）：\n"
        "1. 大佬八卦与言论：马斯克、黄仁勋、奥特曼、扎克伯格、李飞飞等知名人物的最新发言、表态、互怼；\n"
        "2. 钱：融资、估值、收入、价格、裁员、收购，带具体数字的优先；\n"
        "3. 反差：时代变了的冲击感、反常识、「原来已经到这一步了」；\n"
        "另外：中国用户愿意转发到群里的社交谈资（一句话能讲给朋友听、有话题性、不需要专业背景）。\n\n"
        "必须排除：纯论文、教程、小众开发工具/库的版本更新、只有开发者才关心的基准细节；"
        "涉及中国时政、监管表态、政治敏感的内容。\n"
        "加分项：热榜名次靠前（数字越小越热）；素材来源是 X 帖或知名媒体（后面要截图做配图）。\n"
        f"同一事件只能选一条。合格的不足 {need} 条时可以少给，不要拿被排除的类型凑数。\n\n"
        "候选清单：\n" + "\n".join(lines) + "\n\n"
        f"输出严格 JSON 数组，最多 {need} 个元素，元素只允许三个键：\n"
        '- "idx"：整数，候选编号（方括号里的数字，不得编造）；\n'
        '- "angle"：一句话选题角度，中文，不超过 40 字，写清切入点（例如「82 亿美元买下李飞飞的公司，'
        '世界模型成了硬件巨头的必争之地」）；\n'
        '- "slug"：英文小写字母、数字和短横线，不超过 40 个字符，概括事件（例如 amd-buys-world-labs）。\n'
        "事实只能依据清单里的标题和摘要，不要补充清单之外的信息。"
    )


def _parse_picks(raw: Any, pool: List[dict]) -> List[dict]:
    """把 agy 返回值校验成 [{idx, angle, slug}]；无效项（idx 越界、重复、缺 angle）直接丢掉。"""
    if isinstance(raw, dict):
        raw = next((v for v in raw.values() if isinstance(v, list)), [])
    if not isinstance(raw, list):
        raise LLMError(f"agy 返回的不是数组：{str(raw)[:200]}")
    out, seen = [], set()
    for el in raw:
        if not isinstance(el, dict):
            continue
        try:
            idx = int(el.get("idx"))
        except (TypeError, ValueError):
            continue
        angle = _clean_angle(el.get("angle"))
        if not (0 <= idx < len(pool)) or idx in seen or not angle:
            continue
        seen.add(idx)
        out.append({"idx": idx, "angle": angle, "slug": el.get("slug")})
    return out


def pick_topics(cands: List[dict], n: int) -> List[dict]:
    """从候选里按「大佬言论 / 钱 / 反差 / 群聊谈资」标准挑 n 条，返回原候选副本并加 angle 与 slug。

    先滤掉台账里已做的和没有 url 的；agy 返回的编号会校验，越界/重复/缺角度的丢掉；
    有效条数不足且是因为返回项无效（而非模型主动少给）时，对剩余候选补挑一轮。
    agy 调用失败抛 LLMError。
    """
    ledger = load_ledger()
    pool = [c for c in cands
            if c.get("url") and str(c["url"]).startswith("http") and not is_done(c, ledger)]
    picked: List[dict] = []
    taken_slugs: set = set()
    for _ in range(2):
        need = n - len(picked)
        if need <= 0 or not pool:
            break
        raw = agy_json(_pick_prompt(pool, need))
        valid = _parse_picks(raw, pool)
        raw_count = len(raw) if isinstance(raw, list) else len(valid)
        used_idx = set()
        for p in valid:
            if len(picked) >= n:
                break
            c = pool[p["idx"]]
            used_idx.add(p["idx"])
            # 挑中的几条之间也要互相去重（不同来源的同一事件）
            if any(title_similarity(c["title"], x["title"]) >= TITLE_SIM_THRESHOLD for x in picked):
                continue
            slug = _make_slug(p["slug"], c, taken_slugs)
            taken_slugs.add(slug)
            picked.append({**c, "angle": p["angle"], "slug": slug})
        pool = [c for j, c in enumerate(pool) if j not in used_idx]
        if raw_count < need:
            break  # 模型主动少给（合格的不够），不再追问
    return picked[:n]


# ---------------------------------------------------------------- CLI

def _print_candidates(cands: List[dict]) -> None:
    hot = sum(1 for c in cands if c["hot_rank"] is not None)
    print(f"候选 {len(cands)} 条（热榜 {hot} + 精选流 {len(cands) - hot}）")
    for c in cands:
        rank = f"热#{c['hot_rank']}" if c["hot_rank"] is not None else "    "
        print(f"{rank:>4} 分{c['score']:>3} {c['title'][:36]}  | {c['source_name'][:24]}  "
              f"| 关联链接 {len(c['related_urls'])} | {c['url']}")


def _print_picks(picks: List[dict]) -> None:
    for i, p in enumerate(picks, 1):
        rank = f"热榜#{p['hot_rank']}" if p.get("hot_rank") is not None else "精选流"
        print(f"{i}. [{p['slug']}] {p['title']}")
        print(f"   角度：{p['angle']}")
        print(f"   {rank} 评分{p['score']} | {p['url']}")


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m studio.card_topics", description="资讯卡片选题")
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="拉取并合并候选")
    f.add_argument("--json", action="store_true", help="输出完整 JSON")
    p = sub.add_parser("pick", help="拉取候选并让 agy 挑题")
    p.add_argument("--n", type=int, default=5, help="挑几条（默认 5）")
    p.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = ap.parse_args(argv)

    cands = fetch_candidates()
    if args.cmd == "fetch":
        if args.json:
            print(json.dumps(cands, ensure_ascii=False, indent=2))
        else:
            _print_candidates(cands)
        return 0
    picks = pick_topics(cands, args.n)
    if args.json:
        print(json.dumps(picks, ensure_ascii=False, indent=2))
    else:
        print(f"候选 {len(cands)} 条，挑出 {len(picks)} 条")
        _print_picks(picks)
    return 0


if __name__ == "__main__":
    sys.exit(main())
