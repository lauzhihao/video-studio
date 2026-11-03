"""
suggest_egress.py - Google 联想接口（suggestqueries.google.com）的出口闸门。

2026-09-16 本机默认出口被联想接口封禁，而且这个出口和两个频道账号共用同一个代理账号。
所有直接请求联想接口的代码（tools/topic_miner.py、studio/probe.py）都经过这里：
没有设置 TOPIC_MINER_PROXY（一个不挂任何频道账号的代理）就拒绝请求；设置了就只走这个代理，
不再跟随系统代理。选题调研的正路是 tools/topic_research.py。
"""

import os
import urllib.request

EGRESS_ENV = "TOPIC_MINER_PROXY"


class SuggestEgressError(RuntimeError):
    """没有配置隔离出口，拒绝请求联想接口。"""


_openers = {}


def suggest_opener():
    proxy = os.environ.get(EGRESS_ENV, "").strip()
    if not proxy:
        raise SuggestEgressError(
            "拒绝请求 Google 联想接口：本机默认出口自 2026-09-16 起被封，且与频道账号共用。"
            "选题调研请用 python3 tools/topic_research.py run --channel <profile>。"
            f"确需抓联想词，把环境变量 {EGRESS_ENV} 设成一个不挂任何频道账号的代理（http://host:port）。")
    if proxy not in _openers:
        _openers[proxy] = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    return _openers[proxy]
