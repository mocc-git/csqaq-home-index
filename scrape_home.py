#!/usr/bin/env python3
"""GitHub Actions Playwright 首页饰品指数抓取脚本

在 GA runner 内运行，用 Playwright 抓取 CSQAQ 首页饰品指数 K 线和各类指标数据。
输出 home_result.json。

数据来源：
1. GET /proxies/api/v1/current_data — 所有指数当前值 + 武器类型涨跌 + 其他指标
2. GET /proxies/api/v1/sub_data?id={id}&type={type} — 指数 K 线历史（daily/hours，main_data 合成）
3. GET /proxies/api/v1/sub/kline?id={id}&type={type} — 真实 OHLCV 历史（1hour/4hour/1day/7day）
4. GET /api/v1/info/get_rank_list — 涨跌排行（36 条）
5. GET /api/v1/monitor/rank — 库存监控排行（196 条）

用法：
  python scrape_home.py
  python scrape_home.py --indices 1,2,7,8  # 只抓指定指数
  python scrape_home.py --periods 1hour,4hour,1day,7day  # 只抓指定周期
"""

import argparse
import datetime
import json
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

HOME_URL = "https://csqaq.com/home"
RESULT_FILE = "home_result.json"

# 默认抓取的指数 ID（从 current_data 的 sub_index_data 获取）
# id -> (name, name_key)
DEFAULT_INDEX_IDS = [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24]

# 默认抓取的周期（sub_data 旧接口，main_data 合成）
DEFAULT_PERIODS = ["daily"]

# K 线真实 OHLCV 周期（sub/kline 新接口）
# 已移除 4hour，与 SteamDT 保持一致（SteamDT 无 4hour 周期）
DEFAULT_KLINE_PERIODS = ["1hour", "1day", "7day"]


def _get_playwright_utils():
    try:
        from .playwright_utils import create_stealth_context, launch_stealth_browser
        return launch_stealth_browser, create_stealth_context
    except ImportError:
        try:
            from playwright_utils import create_stealth_context, launch_stealth_browser
            return launch_stealth_browser, create_stealth_context
        except ImportError:
            def _launch(pw, headless=True, proxy=None):
                kw = {"headless": headless, "args": ["--disable-blink-features=AutomationControlled", "--no-sandbox"]}
                if proxy:
                    kw["proxy"] = proxy
                return pw.chromium.launch(**kw)

            def _ctx(browser, viewport=None, user_agent=None, locale="zh-CN"):
                ctx = browser.new_context(
                    viewport=viewport or {"width": 1400, "height": 900},
                    user_agent=user_agent or "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                    locale=locale,
                )
                ctx.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
                return ctx

            return _launch, _ctx

# 指数名称映射（用于点击切换）
INDEX_NAME_MAP = {
    1: "饰品指数", 2: "租赁指数", 3: "百元主战", 4: "探员指数", 5: "原皮指数",
    6: "贴纸指数", 7: "匕首指数", 8: "手套指数", 9: "挂件指数", 10: "音乐盒",
    11: "2023巴黎", 12: "2024哥本", 14: "2024上海", 15: "武库指数", 16: "千战指数",
    17: "2025奥斯汀", 18: "一代手套", 19: "二代手套", 20: "三代手套",
    21: "收藏品", 22: "多普勒", 23: "伽玛多普勒", 24: "红皮指数",
}

# 周期切换按钮文本映射（sub_data 旧接口）
PERIOD_BUTTON_MAP = {
    "daily": "日线",
    "hours": "时线",
}

# K 线周期按钮文本映射（sub/kline 新接口，第二套按钮 .item.period）
KLINE_PERIOD_MAP = {
    "1hour": "1小时",
    "1day": "日线",
    "7day": "周线",
}


def _click_index_by_name(page, idx_name):
    """点击指数名称切换（匹配文本内容且可见的叶子元素）"""
    return page.evaluate("""(targetName) => {
        const allElements = document.querySelectorAll('*');
        for (const el of allElements) {
            if (el.textContent.trim() === targetName && el.offsetParent !== null && el.children.length === 0) {
                el.click();
                return true;
            }
        }
        return false;
    }""", idx_name)


def _click_kline_period(page, btn_text):
    """点击 K 线周期按钮（严格限定在 K 线工具栏 .item.period，绝不误点顶部 .ant-segmented 日线退出 K 线模式）"""
    return page.evaluate("""(targetText) => {
        const els = document.querySelectorAll('.item.period');
        for (const el of els) {
            if (el.textContent.trim() === targetText && el.offsetParent !== null) {
                el.click();
                return true;
            }
        }
        return false;
    }""", btn_text)


def _is_in_kline_mode(page):
    """判断当前是否处于 K 线模式（检查 K 线周期工具栏 .item.period 是否可见）"""
    return bool(page.evaluate("""() => {
        const els = document.querySelectorAll('.item.period');
        for (const el of els) {
            if (el.offsetParent !== null) {
                return true;
            }
        }
        return false;
    }"""))


def _click_kline_mode_button(page):
    """点击 .ant-segmented-item 的"K线"按钮，切换到 K 线模式"""
    return page.evaluate("""() => {
        const els = document.querySelectorAll('.ant-segmented-item');
        for (const el of els) {
            if (el.textContent.trim() === 'K线' && el.offsetParent !== null) {
                el.click();
                return true;
            }
        }
        return false;
    }""")


def _ensure_kline_mode(page, wait_timeout_ms=8000):
    """确保页面处于 K 线模式；若意外退回折线模式则自动切回并等待 .item.period 出现"""
    if _is_in_kline_mode(page):
        return True
    if not _click_kline_mode_button(page):
        return False
    waited = 0
    while waited < wait_timeout_ms:
        page.wait_for_timeout(300)
        waited += 300
        if _is_in_kline_mode(page):
            return True
    return _is_in_kline_mode(page)


def _plan_remaining_kline_periods(kline_periods, auto_loaded_period):
    """根据切换指数后自动加载的周期，规划剩余待点击周期顺序（首尾乒乓交替，减少无谓切换）"""
    remaining = [p for p in kline_periods if p != auto_loaded_period]
    if auto_loaded_period == kline_periods[-1] and len(remaining) > 1:
        remaining = list(reversed(remaining))
    return remaining


def _ensure_vol_indicator(page):
    """确保 VOL(成交量) 指标已打开

    点击"指标"按钮打开菜单，检查 VOL(成交量) 是否已选中，
    未选中则点击选中，确保 K 线图显示成交量数据。
    打开后切换其他指标时 VOL 状态会保持，只需在 K 线模式开始时调用一次。

    Returns:
        dict: {success: bool, action: str, was_checked: bool}
    """
    print(f"  [VOL] 确保 VOL(成交量) 指标已打开...", flush=True)

    # 1. 点击"指标"按钮打开菜单
    menu_opened = page.evaluate("""() => {
        const els = document.querySelectorAll('.item.tools');
        for (const el of els) {
            if (el.textContent.trim() === '指标') { el.click(); return true; }
        }
        return false;
    }""")
    if not menu_opened:
        print(f"  [VOL] ✗ 未找到'指标'按钮", flush=True)
        return {"success": False, "action": "menu_not_found", "was_checked": False}
    page.wait_for_timeout(1500)

    # 2. 检查并点击 VOL(成交量)
    result = page.evaluate("""() => {
        const els = document.querySelectorAll('.klinecharts-pro-checkbox');
        for (const el of els) {
            const label = el.querySelector('.label');
            if (label && label.textContent.includes('VOL')) {
                const isChecked = el.classList.contains('checked');
                if (!isChecked) {
                    el.click();
                    return {action: 'opened', wasChecked: false, label: label.textContent};
                }
                return {action: 'already_open', wasChecked: true, label: label.textContent};
            }
        }
        return {action: 'not_found', wasChecked: false};
    }""")
    print(f"  [VOL] 结果: {result}", flush=True)

    # 3. 关闭菜单
    page.evaluate("document.body.click()")
    page.wait_for_timeout(500)

    success = result.get("action") in ("opened", "already_open")
    return {"success": success, **result}


def _extract_sub_kline(last_result):
    """兼容提取上次结果的 sub_kline 字典（支持外层或已展开内层结构）"""
    if not isinstance(last_result, dict):
        return {}
    data_node = last_result.get("data")
    if isinstance(data_node, dict) and isinstance(data_node.get("sub_kline"), dict):
        return data_node.get("sub_kline") or {}
    sub_kline = last_result.get("sub_kline")
    return sub_kline if isinstance(sub_kline, dict) else {}


def _merge_kline_records(existing, incoming):
    """按归一化毫秒时间戳合并并去重 K 线记录（后者覆盖前者），升序返回"""
    merged = {}
    for seq in (existing or [], incoming or []):
        if not isinstance(seq, list):
            continue
        for item in seq:
            if not isinstance(item, dict):
                continue
            t = item.get("t")
            if t is None:
                continue
            try:
                ts = int(t)
            except (ValueError, TypeError):
                continue
            if ts < 10**12:
                ts *= 1000
            norm_item = dict(item)
            norm_item["t"] = ts
            merged[ts] = norm_item
    return [merged[k] for k in sorted(merged.keys())]


def _import_scrape_steamdt():
    """兼容从脚本目录或包路径导入 scrape_steamdt"""
    try:
        from scrape_steamdt import scrape_steamdt
        return scrape_steamdt
    except ImportError:
        from collectors.github_actions.scrape_steamdt import scrape_steamdt
        return scrape_steamdt


def load_last_result(filepath="last_home_result.json"):
    """加载上次采集结果，用于增量模式判断是否跳过dataZoom

    读取上次采集的 home_result.json，统计有完整历史（>=200条1day）的指数数量。
    如果存在完整历史的指数，返回完整数据供合并使用；否则返回None。
    """
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            data = json.load(f)
        sub_kline = _extract_sub_kline(data)
        full_count = 0
        for idx_id_str, info in sub_kline.items():
            if not isinstance(info, dict):
                continue
            periods = info.get("periods", {})
            if isinstance(periods, dict) and len(periods.get("1day", [])) >= 200:
                full_count += 1
        if full_count > 0:
            print(f"  [增量] 加载上次结果: {full_count} 个指数有完整历史", flush=True)
            return data
        else:
            print(f"  [增量] 上次结果无完整历史，将执行全量dataZoom", flush=True)
            return None
    except Exception:
        print(f"  [增量] 无上次结果，将执行全量dataZoom", flush=True)
        return None


def _load_csqaq_full_kline(page, idx_id, period, api_data_ref, max_slides=6):
    """通过 dataZoom 向左滑动加载 csqaq 完整 K 线历史数据

    csqaq 使用 klinecharts-pro 库，通过调用 chart.getDataList() 获取数据。
    滑动策略：多次点击左侧/触发 dataZoom 向左滚动，触发懒加载更多历史数据，
    直到连续两次滑动后数据条数不再增长。

    Args:
        page: Playwright page
        idx_id: 指数ID
        period: 周期字符串
        api_data_ref: api_data dict引用（用于更新sub_kline）
        max_slides: 最大滑动次数
    """
    print(f"  [dataZoom] 加载 {idx_id} {period} 完整历史...", flush=True)
    key = (idx_id, period)

    prev_count = 0
    try:
        initial = api_data_ref.get("sub_kline", {}).get(key, [])
        prev_count = len(initial) if isinstance(initial, list) else 0
    except Exception:
        pass

    if prev_count == 0:
        print(f"  [dataZoom] ⚠ 初始数据为空，跳过滑动", flush=True)
        return prev_count

    chart_expr = """(window.__klineChart || (
        (() => {
            const charts = document.querySelectorAll('div');
            for (const d of charts) {
                if (d.__klinecharts__ || d._chart) return d.__klinecharts__ || d._chart;
            }
            return null;
        })()
    ))"""

    stable_rounds = 0
    for slide_idx in range(max_slides):
        try:
            page.evaluate(f"""{chart_expr} && {chart_expr}.scrollToDataIndex && {chart_expr}.scrollToDataIndex(0)""")
            page.wait_for_timeout(2000)

            current = api_data_ref.get("sub_kline", {}).get(key, [])
            current_count = len(current) if isinstance(current, list) else 0

            if current_count > prev_count:
                print(f"  [dataZoom] 第{slide_idx+1}次滑动: {prev_count} -> {current_count} 条", flush=True)
                prev_count = current_count
                stable_rounds = 0
            else:
                stable_rounds += 1
                if stable_rounds >= 2:
                    print(f"  [dataZoom] 数据不再增长，停止滑动（最终 {current_count} 条）", flush=True)
                    break
        except Exception as e:
            print(f"  [dataZoom] 滑动异常: {e}", flush=True)
            break

    page.wait_for_timeout(1000)
    return prev_count


def scrape_home(page, index_ids, periods, kline_periods=None, skip_steamdt=False, last_result=None, auto_discover_new=False):
    """抓取首页数据

    Args:
        page: Playwright page
        index_ids: 指数 ID 列表
        periods: sub_data 旧接口周期列表（如 ['daily', 'hours']）
        kline_periods: sub/kline 新接口周期列表（如 ['1hour', '4hour', '1day', '7day']），
                       None 表示不抓取真实 OHLCV
        skip_steamdt: D3模式专用，跳过SteamDT采集（由独立线程并行采集）
        auto_discover_new: 为 True 时自动吸收 current_data.sub_index_data 中未硬编码的新板块 ID
    """
    index_ids = list(index_ids or [])
    if kline_periods is None:
        kline_periods = []
    print(f"\n{'='*60}", flush=True)
    print(f"  抓取 CSQAQ 首页饰品指数数据", flush=True)
    print(f"  指数: {index_ids}", flush=True)
    print(f"  周期: {periods}", flush=True)
    print(f"{'='*60}", flush=True)

    result = {
        "scrape_time": datetime.datetime.now().isoformat(),
        "home_url": HOME_URL,
        "current_data": None,
        "sub_data": {},  # {index_id: {period: data}}
        "sub_kline": {},  # {index_id: {period: [{t,o,c,h,l,v}, ...]}}
        "steamdt_kline": {},  # SteamDT双源数据 {broad/block_id: {name, periods: {period: [{t,o,c,h,l,v,tur}]}}}
        "rank_list": None,  # 涨跌排行 36 条
        "monitor_rank": None,  # 库存监控排行 196 条
        "scrape_ok": False,
        "scrape_fail": "",
    }

    # 拦截 API 响应
    api_data = {
        "current_data": None,
        "sub_data": {},  # {(id, type): data}
        "sub_kline": {},  # {(id, type): [{t,o,c,h,l,v}, ...]}
        "sub_kline_seq": {},  # {(id, type): int}
        "rank_list": None,
        "monitor_rank": None,
    }

    def handle_response(response):
        url = response.url
        if "csqaq.com" not in url:
            return
        try:
            if response.status != 200:
                return
            body = response.text()
            if not body or len(body) > 5000000:
                return

            # current_data 接口
            if "/proxies/api/v1/current_data" in url:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("code") == 200 and parsed.get("data"):
                    api_data["current_data"] = parsed["data"]
                    print(f"  [拦截] current_data: {len(body)} bytes", flush=True)
                return

            # sub_data 接口（旧，main_data 合成）
            if "/proxies/api/v1/sub_data" in url:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("code") == 200 and parsed.get("data"):
                    parsed_url = urllib.parse.urlparse(url)
                    params = urllib.parse.parse_qs(parsed_url.query)
                    try:
                        idx_id = int(params.get("id", [0])[0])
                    except (ValueError, TypeError):
                        idx_id = 0
                    idx_type = params.get("type", [""])[0]
                    if idx_id and idx_type:
                        api_data["sub_data"][(idx_id, idx_type)] = parsed["data"]
                        print(f"  [拦截] sub_data id={idx_id} type={idx_type}: {len(body)} bytes", flush=True)
                return

            # sub/kline 接口（新，真实 OHLCV）
            if "/proxies/api/v1/sub/kline" in url:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("code") == 200 and isinstance(parsed.get("data"), list):
                    parsed_url = urllib.parse.urlparse(url)
                    params = urllib.parse.parse_qs(parsed_url.query)
                    try:
                        idx_id = int(params.get("id", [0])[0])
                    except (ValueError, TypeError):
                        idx_id = 0
                    idx_type = params.get("type", [""])[0]
                    if idx_id and idx_type:
                        key = (idx_id, idx_type)
                        merged = _merge_kline_records(api_data["sub_kline"].get(key), parsed["data"])
                        api_data["sub_kline"][key] = merged
                        api_data["sub_kline_seq"][key] = api_data["sub_kline_seq"].get(key, 0) + 1
                        print(f"  [拦截] sub/kline id={idx_id} type={idx_type}: +{len(parsed['data'])} (合并 {len(merged)} 条)", flush=True)
                return

            # get_rank_list 接口（涨跌排行）
            if "/api/v1/info/get_rank_list" in url:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("code") == 200:
                    api_data["rank_list"] = parsed.get("data") or []
                    cnt = len(api_data["rank_list"]) if isinstance(api_data["rank_list"], list) else 0
                    print(f"  [拦截] get_rank_list: {cnt} 条", flush=True)
                return

            # monitor/rank 接口（库存监控排行）
            if "/api/v1/monitor/rank" in url:
                parsed = json.loads(body)
                if isinstance(parsed, dict) and parsed.get("code") == 200:
                    api_data["monitor_rank"] = parsed.get("data") or []
                    cnt = len(api_data["monitor_rank"]) if isinstance(api_data["monitor_rank"], list) else 0
                    print(f"  [拦截] monitor/rank: {cnt} 条", flush=True)
                return
        except Exception as e:
            print(f"  [拦截异常] {type(e).__name__}: {e}", flush=True)

    page.on("response", handle_response)

    try:
        # 1. 访问首页（放宽超时至 60s + 主动轮询等待 current_data 到达，避免死等 8s 误判失败）
        print(f"\n[1] 访问首页...", flush=True)
        page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60000)
        wait_start = time.time()
        while time.time() - wait_start < 25:
            if api_data["current_data"]:
                break
            page.wait_for_timeout(500)
        page.wait_for_timeout(2000)
        print(f"  首页加载完成 ({time.time() - wait_start:.1f}s)", flush=True)

        # 2. 等待 current_data 加载并动态吸收上游新板块（零硬编码）
        print(f"\n[2] 等待 current_data 加载...", flush=True)
        if api_data["current_data"]:
            sub_list = api_data["current_data"].get("sub_index_data", []) or []
            chg_count = len(api_data["current_data"].get("chg_type_data", []) or [])
            print(f"  ✓ current_data: {len(sub_list)} 个指数, {chg_count} 个武器类型", flush=True)
            discovered_new = []
            for item in sub_list:
                if not isinstance(item, dict):
                    continue
                try:
                    sid = int(item.get("id"))
                except (TypeError, ValueError):
                    continue
                sname = str(item.get("name") or "").strip()
                if sname:
                    INDEX_NAME_MAP[sid] = sname
                if auto_discover_new and sid not in DEFAULT_INDEX_IDS and sid not in index_ids:
                    index_ids.append(sid)
                    discovered_new.append(f"{sid}:{sname or sid}")
            if discovered_new:
                print(f"  [自动发现新板块] 动态并入抓取队列: {', '.join(discovered_new)}", flush=True)
        else:
            print(f"  ✗ current_data 未加载", flush=True)

        # 3. 抓取所有指数的 sub_data（旧接口，main_data 合成）
        print(f"\n[3] 抓取所有指数的 sub_data...", flush=True)
        for idx_id in index_ids:
            idx_name = INDEX_NAME_MAP.get(idx_id, f"id={idx_id}")
            for period in periods:
                # 检查是否已有该数据
                if (idx_id, period) in api_data["sub_data"]:
                    print(f"  ✓ {idx_name}({idx_id}) {period}: 已有数据", flush=True)
                    continue

                # 点击指数名称切换
                print(f"  点击 {idx_name}({idx_id})...", flush=True)
                if not _click_index_by_name(page, idx_name):
                    print(f"    ✗ 未找到 {idx_name} 按钮", flush=True)
                    continue

                # 轮询等待默认日线响应到达（避免盲等 5s 及重复点击"日线"触发冗余请求）
                period_btn = PERIOD_BUTTON_MAP.get(period)
                if period == "daily":
                    for _w in range(12):  # 先等 3s
                        if (idx_id, period) in api_data["sub_data"]:
                            break
                        page.wait_for_timeout(250)

                # 若非 daily 或尚未收到 daily 响应，显式点击周期按钮再轮询等待
                if (idx_id, period) not in api_data["sub_data"] and period_btn:
                    print(f"    切换周期到 {period_btn}...", flush=True)
                    page.evaluate("""(targetText) => {
                        const els = document.querySelectorAll('.ant-segmented-item-label, .ant-segmented-item');
                        for (const el of els) {
                            if (el.textContent.trim() === targetText && el.offsetParent !== null) {
                                el.click();
                                return true;
                            }
                        }
                        return false;
                    }""", period_btn)
                    for _w in range(28):  # 最长 7s
                        if (idx_id, period) in api_data["sub_data"]:
                            break
                        page.wait_for_timeout(250)

                # 检查是否获取到数据
                if (idx_id, period) in api_data["sub_data"]:
                    data = api_data["sub_data"][(idx_id, period)]
                    ts_count = len(data.get("timestamp", []))
                    print(f"    ✓ {idx_name} {period}: {ts_count} 条", flush=True)
                else:
                    print(f"    ✗ {idx_name} {period}: 未获取到数据", flush=True)

        # 4. 抓取真实 OHLCV（sub/kline 新接口）
        fresh_kline_keys = set()
        if kline_periods:
            print(f"\n[4] 抓取真实 OHLCV (sub/kline)...", flush=True)
            print(f"  K 线周期: {kline_periods}", flush=True)

            # 4.1 点击"K线"按钮切换到 K 线模式，并等待 .item.period 工具栏渲染就绪
            print(f"  [4.1] 点击 K线 模式按钮...", flush=True)
            if not _ensure_kline_mode(page, wait_timeout_ms=10000):
                print(f"    ✗ 未找到 K线 模式按钮或 K 线工具栏未出现，跳过 sub/kline 抓取", flush=True)
            else:
                page.wait_for_timeout(2000)

                # 4.1.1 确保 VOL(成交量) 指标已打开
                vol_result = _ensure_vol_indicator(page)
                if not vol_result["success"]:
                    print(f"    ⚠ VOL 指标确保失败: {vol_result['action']}，继续采集", flush=True)
                page.wait_for_timeout(1000)

                def _fetch_periods_for_index(idx_id, target_periods, force_switch_away=False):
                    """切换至 idx_id 并抓取目标周期，返回本轮新捕获的周期集合"""
                    idx_name = INDEX_NAME_MAP.get(idx_id, f"id={idx_id}")
                    if not _ensure_kline_mode(page, wait_timeout_ms=8000):
                        print(f"      ✗ K 线模式不可用，跳过 {idx_name}({idx_id})", flush=True)
                        return set()

                    if force_switch_away:
                        # 补抓当前已选中指数时，先切到相邻指数以强制触发重新加载
                        alt_id = 2 if idx_id != 2 else 1
                        alt_name = INDEX_NAME_MAP.get(alt_id, "")
                        if alt_name:
                            _click_index_by_name(page, alt_name)
                            page.wait_for_timeout(1000)

                    print(f"    切换到 {idx_name}({idx_id})...", flush=True)
                    before_seqs = {p: api_data["sub_kline_seq"].get((idx_id, p), 0) for p in kline_periods}
                    if not _click_index_by_name(page, idx_name):
                        print(f"      ✗ 未找到 {idx_name} 按钮", flush=True)
                        return set()

                    # 轮询等待切换指数后自动触发的任意周期 sub/kline 响应（最长 10s，兼容保留上一指数周期的页面行为）
                    auto_loaded_period = None
                    for _w in range(40):
                        for p in kline_periods:
                            if api_data["sub_kline_seq"].get((idx_id, p), 0) > before_seqs[p]:
                                auto_loaded_period = p
                                break
                        if auto_loaded_period:
                            break
                        page.wait_for_timeout(250)

                    got_now = set()
                    if auto_loaded_period:
                        cnt = len(api_data["sub_kline"].get((idx_id, auto_loaded_period), []))
                        fresh_kline_keys.add((idx_id, auto_loaded_period))
                        got_now.add(auto_loaded_period)
                        print(f"      ✓ {idx_name} {auto_loaded_period}: {cnt} 条（切换自动加载）", flush=True)
                        page.wait_for_timeout(400)
                    else:
                        print(f"      ⚠ {idx_name}: 切换后 10s 未见自动周期响应，继续显式点击周期", flush=True)

                    # 规划剩余待点击周期（乒乓交替，下一指数直接复用末尾周期）
                    planned = _plan_remaining_kline_periods(kline_periods, auto_loaded_period)
                    remaining = [p for p in planned if p in target_periods and p not in got_now]

                    for period in remaining:
                        btn_text = KLINE_PERIOD_MAP.get(period)
                        if not btn_text:
                            continue

                        # 每次点击前若恰好已有新响应到达（例如上一个周期延迟返回），直接复用
                        if api_data["sub_kline_seq"].get((idx_id, period), 0) > before_seqs[period]:
                            cnt = len(api_data["sub_kline"].get((idx_id, period), []))
                            fresh_kline_keys.add((idx_id, period))
                            got_now.add(period)
                            print(f"      ✓ {idx_name} {period}: {cnt} 条（已到达）", flush=True)
                            continue

                        success_p = False
                        for click_try in range(2):
                            if not _ensure_kline_mode(page, wait_timeout_ms=6000):
                                print(f"      ✗ K 线模式丢失且恢复失败 ({idx_name} {period})", flush=True)
                                break
                            before_p_seq = api_data["sub_kline_seq"].get((idx_id, period), 0)
                            if click_try == 0:
                                print(f"      点击周期 {btn_text}...", flush=True)
                            else:
                                print(f"      重试点击周期 {btn_text}...", flush=True)
                            if not _click_kline_period(page, btn_text):
                                print(f"      ✗ 未找到 K 线工具栏 {btn_text} 按钮", flush=True)
                                page.wait_for_timeout(800)
                                continue
                            # 轮询等待 API 响应：首轮最长 15s，重试最长 12s
                            wait_steps = 50 if click_try == 0 else 40
                            for _w in range(wait_steps):
                                if api_data["sub_kline_seq"].get((idx_id, period), 0) > before_p_seq:
                                    cnt = len(api_data["sub_kline"].get((idx_id, period), []))
                                    fresh_kline_keys.add((idx_id, period))
                                    got_now.add(period)
                                    print(f"      ✓ {idx_name} {period}: {cnt} 条", flush=True)
                                    success_p = True
                                    page.wait_for_timeout(350)
                                    break
                                page.wait_for_timeout(300)
                            if success_p:
                                break
                            page.wait_for_timeout(800)
                        if not success_p:
                            print(f"      ✗ {idx_name} {period}: 等待超时未获取到新数据", flush=True)
                    return got_now

                # 4.2 特殊处理：当包含默认选中指数(1=饰品指数)时，先切换到其他指数以重置选中状态
                print(f"  [4.2] 特殊处理：检查并重置默认 K 线图选中状态...", flush=True)
                if 1 in index_ids:
                    for reset_id, reset_name in ((3, "百元主战"), (2, "租赁指数")):
                        if _click_index_by_name(page, reset_name):
                            page.wait_for_timeout(1500)
                            print(f"  ✓ 已先切至 {reset_name} 重置默认选中状态", flush=True)
                            break
                else:
                    print(f"    ℹ 指数列表中不含默认选中项(id=1)，无需额外重置", flush=True)

                # 4.3 遍历所有指数 × 所有 K 线周期
                print(f"  [4.3] 遍历 {len(index_ids)} 指数 × {len(kline_periods)} 周期...", flush=True)
                for idx_id in index_ids:
                    _fetch_periods_for_index(idx_id, kline_periods)

                # 4.3b 页内定向补抓本轮缺失的 (idx_id, period)
                missing_map = {}
                for idx_id in index_ids:
                    miss_p = [p for p in kline_periods if (idx_id, p) not in fresh_kline_keys]
                    if miss_p:
                        missing_map[idx_id] = miss_p
                if missing_map:
                    print(f"\n  [4.3b] 页内定向补抓缺失的 sub/kline ({len(missing_map)} 个指数)...", flush=True)
                    for idx_id, miss_p in missing_map.items():
                        _fetch_periods_for_index(idx_id, miss_p, force_switch_away=True)

                # 4.4 dataZoom滑动加载日线完整数据（仅1day）
                # G1: 条件跳过dataZoom（读取上次结果判断）
                print(f"\n  [4.4] dataZoom滑动加载日线完整数据（G1增量模式）...", flush=True)
                target_indices_for_zoom = list(index_ids)
                resolved_last = last_result if last_result is not None else load_last_result()
                last_sub_kline = _extract_sub_kline(resolved_last)
                g1_skipped = 0
                g1_executed = 0
                for idx_id in target_indices_for_zoom:
                    if idx_id not in index_ids:
                        continue
                    if "1day" not in kline_periods:
                        continue
                    idx_name = INDEX_NAME_MAP.get(idx_id, f"id={idx_id}")

                    # G1: 检查上次结果是否已有完整历史（>=200条 1day）
                    last_idx_data = last_sub_kline.get(str(idx_id), {})
                    if not isinstance(last_idx_data, dict):
                        last_idx_data = {}
                    last_periods = last_idx_data.get("periods", {})
                    if not isinstance(last_periods, dict):
                        last_periods = {}
                    last_1day = last_periods.get("1day", [])
                    if isinstance(last_1day, list) and len(last_1day) >= 200:
                        merge_summary = []
                        for period in kline_periods:
                            last_period_data = last_periods.get(period, [])
                            current_period_data = api_data["sub_kline"].get((idx_id, period), [])
                            if not last_period_data and not current_period_data:
                                continue
                            merged_list = _merge_kline_records(last_period_data, current_period_data)
                            api_data["sub_kline"][(idx_id, period)] = merged_list
                            l_cnt = len(last_period_data) if isinstance(last_period_data, list) else 0
                            c_cnt = len(current_period_data) if isinstance(current_period_data, list) else 0
                            merge_summary.append(f"{period}:{l_cnt}+{c_cnt}={len(merged_list)}")
                        print(f"    [增量] 跳过 {idx_name}({idx_id}) dataZoom（合并: {', '.join(merge_summary)}）", flush=True)
                        g1_skipped += 1
                        continue

                    g1_executed += 1
                    if (idx_id, "1day") in api_data["sub_kline"] and len(api_data["sub_kline"][(idx_id, "1day")]) < 200:
                        print(f"    切换到 {idx_name}({idx_id}) 日线执行 dataZoom...", flush=True)
                        if not _ensure_kline_mode(page, wait_timeout_ms=6000):
                            continue
                        if not _click_index_by_name(page, idx_name):
                            print(f"      ✗ 未找到 {idx_name}", flush=True)
                            continue
                        page.wait_for_timeout(1500)
                        _click_kline_period(page, KLINE_PERIOD_MAP["1day"])
                        page.wait_for_timeout(2000)
                        final_count = _load_csqaq_full_kline(page, idx_id, "1day", api_data)
                        print(f"      ✓ {idx_name} 1day 最终: {final_count} 条", flush=True)
                    elif (idx_id, "1day") in api_data["sub_kline"]:
                        cnt_1d = len(api_data["sub_kline"][(idx_id, "1day")])
                        print(f"    ✓ {idx_name}({idx_id}) 1day 已有 {cnt_1d} 条完整历史，无需 dataZoom", flush=True)
                print(f"  [4.4] G1汇总: 跳过{g1_skipped}个, 执行{g1_executed}个", flush=True)

                # 4.5 汇总 sub/kline 抓取结果（区分本轮真实新鲜抓取 vs 历史合并）
                kline_total = len(index_ids) * len(kline_periods)
                kline_fresh = sum(1 for idx_id in index_ids for p in kline_periods if (idx_id, p) in fresh_kline_keys)
                kline_merged = sum(1 for idx_id in index_ids for p in kline_periods if (idx_id, p) in api_data["sub_kline"])
                missing_kline_indices = sorted({
                    idx_id for idx_id in index_ids
                    for p in kline_periods
                    if (idx_id, p) not in fresh_kline_keys
                })
                result["fresh_kline_count"] = kline_fresh
                result["expected_kline_count"] = kline_total
                result["missing_kline_indices"] = missing_kline_indices
                print(
                    f"\n  [4.5] sub/kline 汇总: 本轮新鲜 {kline_fresh}/{kline_total}, 合并后 {kline_merged}/{kline_total}"
                    + (f", 缺失指数={missing_kline_indices}" if missing_kline_indices else ""),
                    flush=True,
                )
        else:
            print(f"\n[4] 跳过 sub/kline 抓取（kline_periods 为空）", flush=True)

        # 5. 整理结果
        print(f"\n[5] 整理结果...", flush=True)
        result["current_data"] = api_data["current_data"]

        for idx_id in index_ids:
            idx_name = INDEX_NAME_MAP.get(idx_id, f"id={idx_id}")
            result["sub_data"][str(idx_id)] = {
                "name": idx_name,
                "id": idx_id,
                "periods": {},
            }
            for period in periods:
                if (idx_id, period) in api_data["sub_data"]:
                    result["sub_data"][str(idx_id)]["periods"][period] = api_data["sub_data"][(idx_id, period)]

        # 整理 sub_kline（真实 OHLCV）
        for idx_id in index_ids:
            idx_name = INDEX_NAME_MAP.get(idx_id, f"id={idx_id}")
            result["sub_kline"][str(idx_id)] = {
                "name": idx_name,
                "id": idx_id,
                "periods": {},
            }
            for period in kline_periods:
                if (idx_id, period) in api_data["sub_kline"]:
                    result["sub_kline"][str(idx_id)]["periods"][period] = api_data["sub_kline"][(idx_id, period)]

        # 整理 rank_list 和 monitor_rank
        result["rank_list"] = api_data["rank_list"]
        result["monitor_rank"] = api_data["monitor_rank"]

        # 6. 采集 SteamDT 双源数据（复用同一 page/context）
        # D3模式：skip_steamdt=True 时跳过，由独立线程并行采集
        if skip_steamdt:
            print(f"\n[6] 跳过 SteamDT 采集（D3模式：由独立线程并行采集）", flush=True)
            result["steamdt_kline"] = {}
        else:
            print(f"\n[6] 采集 SteamDT 大盘+热门板块数据...", flush=True)
            try:
                scrape_steamdt = _import_scrape_steamdt()
                steamdt_result = scrape_steamdt(page)
                result["steamdt_kline"] = steamdt_result.get("indices", {})
                if steamdt_result.get("scrape_ok"):
                    broad = steamdt_result.get("broad", {})
                    blocks = steamdt_result.get("blocks", {})
                    bperiods = list(broad.get("periods", {}).keys()) if broad else []
                    print(f"  ✓ SteamDT 采集成功: 大盘周期{bperiods}, 板块{len(blocks)}个", flush=True)
                else:
                    print(f"  ⚠ SteamDT 采集失败: {steamdt_result.get('scrape_fail', 'unknown')}", flush=True)
            except Exception as e:
                print(f"  ⚠ SteamDT 采集异常: {type(e).__name__}: {e}", flush=True)
                result["steamdt_kline"] = {}

        # 标记成功
        if result["current_data"]:
            result["scrape_ok"] = True
        else:
            result["scrape_fail"] = "无 current_data"

    except Exception as e:
        result["scrape_fail"] = f"{type(e).__name__}: {e}"
        print(f"  [ERROR] {type(e).__name__}: {e}", flush=True)
    finally:
        try:
            page.remove_listener("response", handle_response)
        except Exception:
            pass
    return result


def run_csqaq_subset_thread(subset_index_ids, periods, kline_periods, group_id, last_result=None, auto_discover_new=False):
    """D4线程：独立Playwright实例运行CSQAQ子集采集（跳过SteamDT）

    Args:
        subset_index_ids: 该线程负责的指数ID子集
        periods: sub_data周期
        kline_periods: sub/kline周期
        group_id: 分组ID（用于日志标识）
    """
    print(f"\n[D4-G{group_id}] 启动子集线程, 指数={subset_index_ids}...", flush=True)
    thread_start = datetime.datetime.now()
    try:
        if sync_playwright is None:
            from playwright.sync_api import sync_playwright as _sp
        else:
            _sp = sync_playwright
        with _sp() as p:
            launch_stealth_browser, create_stealth_context = _get_playwright_utils()
            browser = launch_stealth_browser(p, headless=True)

            max_retries = 2
            scrape_result = None
            for attempt in range(max_retries + 1):
                context = create_stealth_context(browser, viewport={"width": 1400, "height": 900})
                page = context.new_page()
                try:
                    scrape_result = scrape_home(page, subset_index_ids, periods,
                                                kline_periods=kline_periods, skip_steamdt=True,
                                                last_result=last_result,
                                                auto_discover_new=auto_discover_new)
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
                if scrape_result and scrape_result.get("scrape_ok"):
                    break
                if attempt < max_retries:
                    backoff = 5 * (attempt + 1)
                    print(f"\n[D4-G{group_id}] 第 {attempt+1} 次抓取失败，重建干净 Context 并等待 {backoff}s 后重试...", flush=True)
                    time.sleep(backoff)

            # 若主抓取成功但存在少数 sub/kline 缺失指数，重建干净 Context 仅定向补抓缺失指数并合并
            if (
                isinstance(scrape_result, dict)
                and scrape_result.get("scrape_ok")
                and kline_periods
                and scrape_result.get("missing_kline_indices")
            ):
                missing_ids = list(scrape_result.get("missing_kline_indices") or [])
                print(f"\n[D4-G{group_id}] 重建干净 Context 定向补抓缺失 sub/kline 指数: {missing_ids}...", flush=True)
                time.sleep(3)
                context = create_stealth_context(browser, viewport={"width": 1400, "height": 900})
                page = context.new_page()
                try:
                    patch_res = scrape_home(
                        page, missing_ids, periods,
                        kline_periods=kline_periods, skip_steamdt=True,
                        last_result=last_result,
                        auto_discover_new=False,
                    )
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
                if isinstance(patch_res, dict) and patch_res.get("scrape_ok"):
                    for sid, sdata in (patch_res.get("sub_data") or {}).items():
                        if isinstance(sdata, dict) and sdata.get("periods"):
                            dst_sd = scrape_result.setdefault("sub_data", {}).setdefault(
                                sid, {"name": sdata.get("name", sid), "id": sdata.get("id"), "periods": {}}
                            )
                            dst_sd.setdefault("periods", {}).update(sdata["periods"])
                    for sid, skdata in (patch_res.get("sub_kline") or {}).items():
                        if isinstance(skdata, dict) and skdata.get("periods"):
                            dst_sk = scrape_result.setdefault("sub_kline", {}).setdefault(
                                sid, {"name": skdata.get("name", sid), "id": skdata.get("id"), "periods": {}}
                            )
                            dst_periods = dst_sk.setdefault("periods", {})
                            for p_key, p_rows in skdata["periods"].items():
                                if p_rows:
                                    dst_periods[p_key] = _merge_kline_records(dst_periods.get(p_key), p_rows)
                    still_missing = list(patch_res.get("missing_kline_indices") or [])
                    scrape_result["missing_kline_indices"] = still_missing
                    print(
                        f"[D4-G{group_id}] 干净 Context 补抓完成，剩余缺失指数: {still_missing or '无'}",
                        flush=True,
                    )

            browser.close()

        elapsed = (datetime.datetime.now() - thread_start).total_seconds()
        print(f"[D4-G{group_id}] 完成, 耗时 {elapsed:.0f}s", flush=True)
        return scrape_result
    except Exception as e:
        print(f"[D4-G{group_id}] FATAL: {type(e).__name__}: {e}", flush=True)
        return {"scrape_ok": False, "scrape_fail": f"FATAL: {type(e).__name__}: {e}"}


def run_steamdt_thread():
    """D4线程：独立Playwright实例运行SteamDT采集"""
    print(f"\n[D4-SteamDT] 启动独立线程...", flush=True)
    thread_start = datetime.datetime.now()
    try:
        scrape_steamdt = _import_scrape_steamdt()
        if sync_playwright is None:
            from playwright.sync_api import sync_playwright as _sp
        else:
            _sp = sync_playwright
        with _sp() as p:
            launch_stealth_browser, create_stealth_context = _get_playwright_utils()
            browser = launch_stealth_browser(p, headless=True)
            context = create_stealth_context(browser, viewport={"width": 1400, "height": 900})
            page = context.new_page()

            steamdt_result = scrape_steamdt(page)

            browser.close()

        elapsed = (datetime.datetime.now() - thread_start).total_seconds()
        print(f"[D4-SteamDT] 完成, 耗时 {elapsed:.0f}s", flush=True)
        return steamdt_result
    except Exception as e:
        print(f"[D4-SteamDT] FATAL: {type(e).__name__}: {e}", flush=True)
        return {"scrape_ok": False, "scrape_fail": f"FATAL: {type(e).__name__}: {e}"}


def main():
    parser = argparse.ArgumentParser(description="CSQAQ 首页饰品指数抓取（D4 6context并行）")
    parser.add_argument("--indices", default="", help="逗号分隔的指数 ID（默认全部）")
    parser.add_argument("--periods", default="", help="逗号分隔的 sub_data 周期（默认 daily,hours）")
    parser.add_argument("--kline-periods", default="",
                        help="逗号分隔的 sub/kline 周期（默认 1hour,1day,7day；传 'none' 跳过）")
    args = parser.parse_args()

    print("=" * 60, flush=True)
    print("  CSQAQ 6context并行抓取（D4全并行模式）", flush=True)
    print("=" * 60, flush=True)

    # 解析参数
    if args.indices:
        index_ids = []
        for x in args.indices.split(","):
            s = x.strip()
            if s:
                try:
                    index_ids.append(int(s))
                except ValueError:
                    print(f"[ERROR] 无效指数 ID: {s}", flush=True)
                    sys.exit(1)
    else:
        index_ids = list(DEFAULT_INDEX_IDS)

    if args.periods:
        periods = [x.strip() for x in args.periods.split(",") if x.strip()]
    else:
        periods = DEFAULT_PERIODS

    # K 线真实 OHLCV 周期
    if args.kline_periods == "none":
        kline_periods = []
    elif args.kline_periods:
        kline_periods = [x.strip() for x in args.kline_periods.split(",") if x.strip()]
    else:
        kline_periods = DEFAULT_KLINE_PERIODS

    # D4v4: 单浏览器串行抓取全部 CSQAQ 指数（彻底消除 2 核 runner 并发争抢与同 IP 并发限流，
    # 配合自动周期感知 + 乒乓周期顺序 + 页内/干净Context定向补抓，耗时更短且 23/23 100% 稳定），
    # 完成后再串行运行 SteamDT。
    num_groups = 1
    groups = [list(index_ids)] if index_ids else []
    for i, g in enumerate(groups):
        print(f"  G{i+1}: {g}", flush=True)

    print(f"  sub_data 周期: {periods}", flush=True)
    print(f"  sub/kline 周期: {kline_periods}", flush=True)
    print(f"  模式: D4v4（单浏览器串行CSQAQ + 严格K线模式守卫 + 定向补抓 + SteamDT 串行）", flush=True)

    start_time = datetime.datetime.now()

    result = {
        "version": "v2_d4_parallel",
        "start_time": start_time.isoformat(),
        "home_url": HOME_URL,
        "indices": index_ids,
        "periods": periods,
        "kline_periods": kline_periods,
        "data": None,
    }

    last_result = load_last_result() or {}

    try:
        group_map = {i + 1: group for i, group in enumerate(groups) if group}
        group_results = {}
        with ThreadPoolExecutor(max_workers=max(len(group_map), 1)) as executor:
            future_groups = {}
            for gid, group in group_map.items():
                future_groups[gid] = executor.submit(
                    run_csqaq_subset_thread, group, periods, kline_periods, gid, last_result,
                    auto_discover_new=(gid == 1 and not args.indices))
                if gid < len(group_map):
                    time.sleep(5)  # 错峰 5 秒启动，避免首屏并发打爆 2 核 runner

            for gid, future in future_groups.items():
                group_results[gid] = future.result()

        # 失败组无并发单线程兜底补跑 1 次
        for gid, gres in list(group_results.items()):
            if not (isinstance(gres, dict) and gres.get("scrape_ok")):
                print(f"\n[D4v3] G{gid} 并发阶段未成功，无并发单线程补跑 1 次...", flush=True)
                time.sleep(5)
                group_results[gid] = run_csqaq_subset_thread(
                    group_map[gid], periods, kline_periods, gid, last_result,
                    auto_discover_new=(gid == 1 and not args.indices),
                )

        # SteamDT 在 CSQAQ 完成后串行运行，彻底避免抢占 CSQAQ 资源
        steamdt_result = run_steamdt_thread()

        # 合并3个CSQAQ子集结果（D6 Option A: 全部非空子集均成功才算 scrape_ok）
        merged = {
            "current_data": None,
            "sub_data": {},
            "sub_kline": {},
            "rank_list": None,
            "monitor_rank": None,
            "steamdt_kline": {},
            "groups_ok": 0,
            "groups_total": len(group_results),
            "failed_groups": [],
            "partial_fail": False,
            "scrape_ok": False,
            "scrape_fail": "",
        }
        ok_count = 0
        failed_groups = []
        fail_msgs = []
        for gid, gres in group_results.items():
            if not isinstance(gres, dict):
                failed_groups.append(gid)
                fail_msgs.append(f"G{gid}:无结果")
                print(f"[D4v2] G{gid} FAILED: 无结果", flush=True)
                continue
            if gres.get("scrape_ok"):
                ok_count += 1
                if not merged["current_data"]:
                    merged["current_data"] = gres.get("current_data")
                if not merged["rank_list"]:
                    merged["rank_list"] = gres.get("rank_list")
                if not merged["monitor_rank"]:
                    merged["monitor_rank"] = gres.get("monitor_rank")
                g_sub_data = gres.get("sub_data") if isinstance(gres.get("sub_data"), dict) else {}
                g_sub_kline = gres.get("sub_kline") if isinstance(gres.get("sub_kline"), dict) else {}
                merged["sub_data"].update(g_sub_data)
                merged["sub_kline"].update(g_sub_kline)
                print(f"[D4v2] G{gid} OK: {len(g_sub_kline)} indices", flush=True)
            else:
                failed_groups.append(gid)
                fail_msg = gres.get('scrape_fail', 'unknown')
                fail_msgs.append(f"G{gid}:{fail_msg}")
                print(f"[D4v2] G{gid} FAILED: {fail_msg}", flush=True)

        total_groups = len(group_results)
        merged["groups_ok"] = ok_count
        merged["groups_total"] = total_groups
        merged["failed_groups"] = failed_groups
        merged["partial_fail"] = (0 < ok_count < total_groups)
        merged["scrape_ok"] = (total_groups > 0 and ok_count == total_groups)
        merged["scrape_fail"] = "; ".join(fail_msgs) if fail_msgs else ""

        # 合并SteamDT结果
        if isinstance(steamdt_result, dict) and steamdt_result.get("scrape_ok"):
            merged["steamdt_kline"] = steamdt_result.get("indices", {})
            print(f"\n[D4v2] SteamDT 结果已合并", flush=True)
        else:
            sd_fail = steamdt_result.get('scrape_fail', 'unknown') if isinstance(steamdt_result, dict) else 'unknown'
            print(f"\n[D4v2] ⚠ SteamDT 采集失败: {sd_fail}", flush=True)

        print(f"[D4v2] CSQAQ子集成功: {ok_count}/{total_groups}", flush=True)

        result["data"] = merged

    except Exception as e:
        print(f"\n[FATAL] {type(e).__name__}: {e}", flush=True)
        result["data"] = {
            "scrape_ok": False,
            "scrape_fail": f"FATAL: {type(e).__name__}: {e}",
        }

    end_time = datetime.datetime.now()
    result["end_time"] = end_time.isoformat()
    result["total_duration_seconds"] = (end_time - start_time).total_seconds()

    # 保存结果
    with open(RESULT_FILE, "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False)

    # 汇总
    print(f"\n{'='*60}", flush=True)
    print(f"  汇总", flush=True)
    print(f"{'='*60}", flush=True)
    try:
        data_node = result.get("data")
        if isinstance(data_node, dict):
            ok = "✓" if data_node.get("scrape_ok") else "✗"
            print(f"  状态: {ok} {data_node.get('scrape_fail', '')}", flush=True)
            cd = data_node.get("current_data")
            if isinstance(cd, dict):
                sub_idx_list = cd.get('sub_index_data') if isinstance(cd.get('sub_index_data'), list) else []
                chg_type_list = cd.get('chg_type_data') if isinstance(cd.get('chg_type_data'), list) else []
                print(f"  current_data: {len(sub_idx_list)} 个指数, {len(chg_type_list)} 个武器类型", flush=True)

            sub_data = data_node.get("sub_data") if isinstance(data_node.get("sub_data"), dict) else {}
            total_kline = 0
            for idx_id, info in sub_data.items():
                if not isinstance(info, dict):
                    continue
                idx_label = info.get("name", idx_id)
                periods_map = info.get("periods") if isinstance(info.get("periods"), dict) else {}
                for period, pdata in periods_map.items():
                    ts_list = pdata.get("timestamp") if isinstance(pdata, dict) and isinstance(pdata.get("timestamp"), list) else []
                    ts_count = len(ts_list)
                    total_kline += ts_count
                    print(f"  sub_data id={idx_id}({idx_label}) {period}: {ts_count} 条", flush=True)
            print(f"  sub_data K线总条数: {total_kline}", flush=True)

            # sub_kline 汇总
            sub_kline = data_node.get("sub_kline") if isinstance(data_node.get("sub_kline"), dict) else {}
            total_kline_ohlc = 0
            success_count = 0
            for idx_id, info in sub_kline.items():
                if not isinstance(info, dict):
                    continue
                idx_label = info.get("name", idx_id)
                periods_map = info.get("periods") if isinstance(info.get("periods"), dict) else {}
                for period, kline_data in periods_map.items():
                    cnt = len(kline_data) if isinstance(kline_data, list) else 0
                    total_kline_ohlc += cnt
                    success_count += 1
                    print(f"  sub_kline id={idx_id}({idx_label}) {period}: {cnt} 条", flush=True)
            expected = len(index_ids) * len(kline_periods)
            fail_count = max(0, expected - success_count)
            print(f"  sub_kline 真实 OHLCV 总条数: {total_kline_ohlc}", flush=True)
            print(f"  sub_kline 成功率: {success_count}/{expected}（失败 {fail_count}）", flush=True)

            # rank_list 和 monitor_rank 汇总
            rank_list = data_node.get("rank_list") if isinstance(data_node.get("rank_list"), list) else []
            monitor_rank = data_node.get("monitor_rank") if isinstance(data_node.get("monitor_rank"), list) else []
            print(f"  rank_list: {len(rank_list)} 条", flush=True)
            print(f"  monitor_rank: {len(monitor_rank)} 条", flush=True)

            # steamdt_kline 汇总
            steamdt = data_node.get("steamdt_kline") if isinstance(data_node.get("steamdt_kline"), dict) else {}
            if steamdt:
                steamdt_total = 0
                for sid, sinfo in steamdt.items():
                    if not isinstance(sinfo, dict):
                        continue
                    s_periods = sinfo.get("periods") if isinstance(sinfo.get("periods"), dict) else {}
                    for pk, pdata in s_periods.items():
                        cnt = len(pdata) if isinstance(pdata, list) else 0
                        steamdt_total += cnt
                broad = steamdt.get("broad") if isinstance(steamdt.get("broad"), dict) else {}
                broad_periods = broad.get("periods") if isinstance(broad.get("periods"), dict) else {}
                bperiods = list(broad_periods.keys())
                block_cnt = max(0, len(steamdt) - (1 if "broad" in steamdt else 0))
                print(f"  steamdt_kline: 大盘周期{bperiods}, 板块{block_cnt}个, 总{steamdt_total}条", flush=True)
            else:
                print(f"  steamdt_kline: 无数据", flush=True)
    except Exception as sum_err:
        print(f"  [汇总打印异常] {type(sum_err).__name__}: {sum_err}", flush=True)
    print(f"  耗时: {result['total_duration_seconds']:.0f}s", flush=True)
    print(f"  结果: {RESULT_FILE}", flush=True)

    if not (isinstance(result.get("data"), dict) and result["data"].get("scrape_ok")):
        sys.exit(1)


if __name__ == "__main__":
    main()
