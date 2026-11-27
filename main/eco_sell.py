"""
获取隶属于trade_list的库存信息，只保留用于出售的信息。
将同market_hash_name的所有磨损区间取并，获取一次在售数据进行缓存
依据相邻两个参数区间，从低磨损到高磨损价格又高到低为合理
相邻区间跨外观边界也参与比较：极限磨损的一侧会参考相邻外观的最接近区间，因此缓存按饰品基础名跨外观合并
用出售信息和缓存磨损&价格区间进行判断，合理类产品自动比最低价低0.01上架出售
- 库存筛选同时包含待上架（Status=1）与在售（Status=2）的目标物品。
- 在售目标物品与待上架物品共用同一套定价规则（当前区间最低价-0.01，
  相邻区间价格合理性判断；计算最低价时排除自己的在售）。
- 在售物品算出价格后通过 GoodsPublishedBatchEdit 批量更新售价，完成重新上架；
- 定价后按 外观 hash_name + 当前磨损区间 查询 GetPurchaseList，取该物品磨损
  可成交的最高求购价（数量>0；款式/淬火/渐变限制由供应接口按库存实际属性匹配）。
- 求购价高于当前区间合理价（最低在售-0.01）时不再上架/改价，直接调用
  PurchaseSaleSupply 把库存丢给求购单，SellPrice 使用求购价。
- 在售物品先用 OffshelfGoods 批量下架再丢求购；下架失败保持原上架，丢求购
  失败则按合理价重新上架。
   运行解释器：系统 Python（已在 PATH 中，依赖 cryptography）
   python main/eco_sell.py          # 按 TEST_MODE 运行
   python main/eco_sell.py --live   # 真实上架/重上架
   python main/eco_sell.py --test   # 测试模式
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from dataclasses import dataclass, field
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent  # 项目根目录（本文件在 main/ 下）
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from service.ecosteam import BoundSteamAccount, ECOSteamAPIError, ECOSteamClient  # noqa: E402

ENV_FILE = ROOT / "config" / ".env"
TRADE_LIST_FILE = ROOT / "config" / "trade_list.json"
CONTAINERS_FILE = ROOT / "config" / "containers.json"
WEAR_FILE = ROOT / "config" / "wear.json"

# 测试开关：True 时不真实上架/重新上架/丢求购，并且冷却中（CanPublish=False）的目标物品也参与判断
TEST_MODE = True
UNDERCUT = Decimal("0.01")  # 比最低价低多少
MIN_PRICE = Decimal("0.01")
PRICE_STEP = Decimal("0.01")  # 平台价格精度
REQUEST_INTERVAL = 1.0  # 接口请求间隔（秒）

ACCOUNT_STATUS = {0: "None", 1: "正常", 2: "异常", 3: "暂挂"}
STOCK_WAIT_PUBLISH = 1  # SteamStockStatusEnum: 待上架=1
STOCK_ON_SALE = 2  # SteamStockStatusEnum: 出售上架=2
MAX_BATCH_EDIT = 100  # 批量改价接口单次上限

CATEGORY_BY_EXTERIOR = {
    "Factory New": "factory_new",
    "Minimal Wear": "minimal_wear",
    "Field-Tested": "field_tested",
    "Well-Worn": "well_worn",
    "Battle-Scarred": "battle_scarred",
}
EXTERIOR_RE = re.compile(r"^(?P<base>.+?) \((?P<exterior>[^()]+)\)$")
PREFIX_RE = re.compile(r"^(?:★\s*)?(?:StatTrak™\s+|Souvenir\s+)?")


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class SellItem:
    """只保留出售需要的库存字段。"""

    steam_id: str
    nickname: str
    stock_id: str
    asset_id: str
    hash_name: str
    wear: Decimal
    status: int
    can_publish: bool
    remark: str | None


@dataclass
class IntervalPrice:
    start: Decimal
    end: Decimal
    price: Decimal | None
    count: int


@dataclass
class MarketCache:
    """同一饰品（不含外观）的连续磨损边界和各查询区间的最低价。"""

    family: str
    bounds: list[Decimal]
    intervals: dict[int, IntervalPrice] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 配置读取与名称解析
# ---------------------------------------------------------------------------


def load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_target_names() -> set[str]:
    """trade_list.json 中的武器箱/终端名 -> 其包含的饰品基础名集合。

    trade_list 中的条目若不在 containers.json 中，则视为饰品基础名本身。
    """
    containers = load_json(CONTAINERS_FILE) if CONTAINERS_FILE.is_file() else {}
    names: set[str] = set()
    for entry in load_json(TRADE_LIST_FILE):
        if entry in containers:
            names.update(containers[entry])
        else:
            print(f"[提示] {entry} 不在 {CONTAINERS_FILE.name} 中，按饰品名直接匹配")
            names.add(entry)
    return names


def split_hash_name(hash_name: str) -> tuple[str, str | None]:
    """'StatTrak™ P250 | Kintsugi (Well-Worn)' -> ('P250 | Kintsugi', 'Well-Worn')"""
    match = EXTERIOR_RE.match(hash_name)
    if not match or match.group("exterior") not in CATEGORY_BY_EXTERIOR:
        return PREFIX_RE.sub("", hash_name), None
    return PREFIX_RE.sub("", match.group("base")), match.group("exterior")


def combine_wear_bounds(
    config: dict[str, list[Decimal]],
) -> tuple[list[Decimal], dict[str, tuple[int, int]]]:
    """把各外观的区间边界按磨损从低到高拼成一条连续边界表。

    相邻外观共享边界（0.07/0.15/0.38/0.45），拼接时只保留一份，
    这样相邻区间就能跨外观直接比较（如极限酒精 <-> 略磨最高磨损区间）。
    返回 (连续边界表, 外观 -> 该外观占用的区间下标范围 [起, 止))。
    """
    missing = [c for c in CATEGORY_BY_EXTERIOR.values() if c not in config]
    if missing:
        raise ValueError(f"wear.json 缺少外观区间: {', '.join(missing)}")
    bounds: list[Decimal] = []
    ranges: dict[str, tuple[int, int]] = {}
    for exterior, category in CATEGORY_BY_EXTERIOR.items():
        part = [Decimal(str(value)) for value in config[category]]
        start = len(bounds) - 1 if bounds else 0
        if bounds and part and bounds[-1] == part[0]:
            part = part[1:]
        bounds.extend(part)
        ranges[exterior] = (start, len(bounds) - 1)
    return bounds, ranges


def wear_layout() -> tuple[list[Decimal], dict[str, tuple[int, int]]]:
    return combine_wear_bounds(load_json(WEAR_FILE))


def wear_bounds(hash_name: str) -> list[Decimal] | None:
    """饰品所属外观及其相邻外观的连续磨损区间边界。"""
    _, exterior = split_hash_name(hash_name)
    if exterior is None:
        return None
    return wear_layout()[0]


def exterior_of(ranges: dict[str, tuple[int, int]], index: int) -> str:
    for exterior, (start, stop) in ranges.items():
        if start <= index < stop:
            return exterior
    raise ValueError(f"区间下标 {index} 超出 wear.json 配置范围")


def family_key(hash_name: str) -> str:
    """去掉外观后缀，同一饰品的五个外观得到同一个键（保留 ★/StatTrak/Souvenir 前缀）。"""
    _, exterior = split_hash_name(hash_name)
    if exterior is None:
        return hash_name
    return hash_name[: -len(f" ({exterior})")]


def find_interval(bounds: list[Decimal], wear: Decimal) -> int | None:
    for i, (start, end) in enumerate(zip(bounds, bounds[1:])):
        if start <= wear < end or wear == end == bounds[-1]:
            return i
    return None


def money(value: Decimal | None) -> str:
    return "-" if value is None else f"¥{value.quantize(Decimal('0.01'))}"


# ---------------------------------------------------------------------------
# 1. 可用 Steam 账号
# ---------------------------------------------------------------------------


def available_accounts(client: ECOSteamClient) -> list[BoundSteamAccount]:
    accounts: list[BoundSteamAccount] = []
    page_index = 1
    while True:
        page = client.list_bound_steam_accounts(page_index=page_index)
        accounts.extend(page.items)
        if page_index * page.page_size >= page.total_record:
            break
        page_index += 1
        time.sleep(REQUEST_INTERVAL)

    usable = []
    for account in accounts:
        name = account.nickname or account.steam_id
        status = ACCOUNT_STATUS.get(account.account_status, str(account.account_status))
        if account.account_status != 1:
            print(
                f"[账号不可用] {name}({account.steam_id}) 状态={status}，"
                f"请在 ECOSteam 重新绑定/恢复该 Steam 账号后再运行"
            )
            continue
        if account.inventory_status and account.inventory_status != "公开":
            print(
                f"[账号不可用] {name}({account.steam_id}) 库存={account.inventory_status}，"
                f"请在 Steam 将库存设为公开后再运行"
            )
            continue
        print(f"[账号可用] {name}({account.steam_id})")
        usable.append(account)
    return usable


# ---------------------------------------------------------------------------
# 2. 目标库存（只保留出售信息）
# ---------------------------------------------------------------------------


def collect_inventory(
    client: ECOSteamClient,
    accounts: list[BoundSteamAccount],
    targets: set[str],
    test_mode: bool,
) -> tuple[list[SellItem], set[str]]:
    """返回 (待上架/在售的目标物品, 自己所有资产的 AssetId)。

    待上架（Status=1）与在售（Status=2）的目标物品都会进入后续定价流程：
    前者上架，后者按同一价格重新上架。
    AssetId 集合用于在计算市场最低价时排除自己已上架的商品，避免自己压自己。
    """
    items: list[SellItem] = []
    own_assets: set[str] = set()
    for n, account in enumerate(accounts):
        if n:
            time.sleep(REQUEST_INTERVAL)
        page_index = 1
        while True:
            page = client.query_steam_inventory(account, page_index=page_index)
            for raw in page.items:
                own_assets.add(str(raw.get("AssetId")))
                hash_name = str(raw.get("HashName") or "")
                base, exterior = split_hash_name(hash_name)
                if base not in targets or exterior is None:
                    continue
                try:
                    status = int(raw.get("Status"))
                except (TypeError, ValueError):
                    continue
                if status not in (STOCK_WAIT_PUBLISH, STOCK_ON_SALE):
                    continue
                can_publish = bool(raw.get("CanPublish"))
                if status == STOCK_WAIT_PUBLISH and not can_publish and not test_mode:
                    continue
                items.append(
                    SellItem(
                        steam_id=account.steam_id,
                        nickname=account.nickname or account.steam_id,
                        stock_id=str(raw["StockId"]),
                        asset_id=str(raw.get("AssetId") or ""),
                        hash_name=hash_name,
                        wear=Decimal(str(raw.get("PaintWear"))),
                        status=status,
                        can_publish=can_publish,
                        remark=raw.get("PublishRemark"),
                    )
                )
            if page_index * page.page_size >= page.total_record:
                break
            page_index += 1
            time.sleep(REQUEST_INTERVAL)
    return items, own_assets


# ---------------------------------------------------------------------------
# 3. 同一饰品（五个外观）取并区间，一次获取在售数据并缓存
# ---------------------------------------------------------------------------


def _group_intervals(items: list[SellItem], bounds: list[Decimal]) -> dict[str, list[int]]:
    """按饰品基础名归集库存所在区间；磨损不在配置范围内时跳过。"""
    groups: dict[str, list[int]] = {}
    for item in items:
        index = find_interval(bounds, item.wear)
        if index is None:
            print(f"[跳过] {item.hash_name} 磨损 {item.wear} 不在 wear.json 配置区间内")
            continue
        groups.setdefault(family_key(item.hash_name), []).append(index)
    return groups


def _needed_intervals(held: list[int], last_index: int) -> set[int]:
    """当前区间 + 两侧相邻区间；相邻区间可能属于相邻外观。"""
    needed: set[int] = set()
    for index in held:
        needed.update(i for i in (index - 1, index, index + 1) if 0 <= i <= last_index)
    return needed


def _query_plan(needed: set[int], ranges: dict[str, tuple[int, int]]) -> dict[str, list[int]]:
    """相邻外观的在售属于另一个 hash_name，按外观分组查询。"""
    queries: dict[str, list[int]] = {}
    for i in sorted(needed):
        queries.setdefault(exterior_of(ranges, i), []).append(i)
    return queries


def _add_listing(
    cache: MarketCache,
    hash_name: str,
    listing: dict[str, Any],
    own_assets: set[str],
    bounds: list[Decimal],
) -> None:
    """把一条在售记录并入缓存对应区间的最低价与数量。"""
    if listing.get("HashName") != hash_name or str(listing.get("AssetId")) in own_assets:
        return
    wear = Decimal(str(listing["PaintWear"]))
    price = Decimal(str(listing["SellingPrice"]))
    index = find_interval(bounds, wear)
    if index is None or index not in cache.intervals or price <= 0:
        return
    slot = cache.intervals[index]
    slot.count += 1
    if slot.price is None or price < slot.price:
        slot.price = price


def _query_exterior(
    client: ECOSteamClient,
    cache: MarketCache,
    family: str,
    exterior: str,
    indices: list[int],
    own_assets: set[str],
    bounds: list[Decimal],
) -> None:
    """分页拉取某外观区间的在售，写入缓存。"""
    hash_name = f"{family} ({exterior})"
    start, end = bounds[min(indices)], bounds[max(indices) + 1]
    page_index = 1
    while True:
        page = client.list_sell_goods(
            hash_name,
            start_wear=start,
            end_wear=end,
            page_index=page_index,
        )
        for listing in page.items:
            _add_listing(cache, hash_name, listing, own_assets, bounds)
        if not page.items or page_index * page.page_size >= page.total_record:
            break
        page_index += 1
        time.sleep(REQUEST_INTERVAL)


def build_market_cache(
    client: ECOSteamClient,
    items: list[SellItem],
    own_assets: set[str],
) -> dict[str, MarketCache]:
    bounds, ranges = wear_layout()
    last_index = len(bounds) - 2
    groups = _group_intervals(items, bounds)

    caches: dict[str, MarketCache] = {}
    first_query = True
    for family, held in groups.items():
        cache = MarketCache(family, bounds)
        needed = _needed_intervals(held, last_index)
        for i in needed:
            cache.intervals[i] = IntervalPrice(bounds[i], bounds[i + 1], None, 0)
        for exterior, indices in _query_plan(needed, ranges).items():
            if not first_query:
                time.sleep(REQUEST_INTERVAL)
            first_query = False
            _query_exterior(client, cache, family, exterior, indices, own_assets, bounds)
        caches[family] = cache
    return caches


# ---------------------------------------------------------------------------
# 4. 合理性判断与定价
# ---------------------------------------------------------------------------


def decide_price(cache: MarketCache, wear: Decimal) -> tuple[Decimal | None, str]:
    """当前区间与两侧相邻区间（可跨外观），磨损由低到高价格由高到低(不增)时为合理。"""
    index = find_interval(cache.bounds, wear)
    current = cache.intervals.get(index) if index is not None else None
    if current is None or current.price is None:
        return None, "当前磨损区间无在售"
    window = [cache.intervals[i] for i in (index - 1, index, index + 1) if i in cache.intervals]
    prices = [slot.price for slot in window if slot.price is not None]
    if len(prices) < 2:
        return None, "相邻区间无在售，无法判断合理性"
    if not all(a >= b for a, b in zip(prices, prices[1:])):
        return None, "相邻区间价格不满足低磨损高价，判定不合理"
    price = (current.price - UNDERCUT).quantize(PRICE_STEP)
    if price < MIN_PRICE:
        return None, f"最低价 {money(current.price)} 无法再降 {UNDERCUT}"
    return price, "合理"


# ---------------------------------------------------------------------------
# 5. 求购价查询（GetPurchaseList）与丢求购（PurchaseSaleSupply）
# ---------------------------------------------------------------------------


def as_decimal(value: Any, default: Decimal = Decimal(0)) -> Decimal:
    """尽量转成有限 Decimal；失败时返回 default。"""
    try:
        result = Decimal(str(value))
    except (ArithmeticError, ValueError):
        return default
    return result if result.is_finite() else default


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def best_purchase_price(orders: list[dict[str, Any]], wear: Decimal) -> Decimal | None:
    """该物品磨损可成交的最高求购单价。

    数量为 0 的求购单跳过；WearMin/WearMax 为 -1 表示不限磨损。
    款式/淬火/渐变等限制由 PurchaseSaleSupply 服务端按库存实际属性匹配，
    这里只按已知磨损预筛，匹配失败会回退到正常上架。
    """
    best: Decimal | None = None
    for order in orders:
        if as_int(order.get("CurCount")) <= 0:
            continue
        low = as_decimal(order.get("WearMin"), Decimal(-1))
        high = as_decimal(order.get("WearMax"), Decimal(-1))
        if low > 0 and wear < low:
            continue
        if 0 < high < 1 and wear > high:
            continue
        price = as_decimal(order.get("UnitPrice"), Decimal(0))
        if price <= 0:
            continue
        if best is None or price > best:
            best = price
    return best


class PurchaseBook:
    """按 (外观 hash_name, 磨损区间) 缓存的求购行情查询。"""

    def __init__(self, client: ECOSteamClient) -> None:
        self.client = client
        self._orders: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._queried = False

    def best_price(self, item: SellItem, index: int, bounds: list[Decimal]) -> Decimal | None:
        key = (item.hash_name, index)
        if key not in self._orders:
            if self._queried:
                time.sleep(REQUEST_INTERVAL)
            self._queried = True
            start, end = bounds[index], bounds[index + 1]
            try:
                self._orders[key] = self.client.list_purchase_goods(
                    item.hash_name,
                    wear_min=start,
                    wear_max=end,
                )
            except (ECOSteamAPIError, ValueError) as exc:
                print(f"[求购查询失败] {item.hash_name} 磨损区间 [{start}, {end})，按无求购处理: {exc}")
                self._orders[key] = []
        return best_purchase_price(self._orders[key], item.wear)


def offer_to_purchase(client: ECOSteamClient, item: SellItem, bid: Decimal) -> None:
    """把一件库存直接供应给求购单，SellPrice 用求购价保证成交价不低于该出价。"""
    price = bid.quantize(PRICE_STEP, rounding=ROUND_DOWN)
    client.supply_purchase_sale(item.hash_name, [item.stock_id], price)


def _chunk_assets(
    chunk: list[tuple[SellItem, Decimal, Decimal]],
) -> tuple[list[dict[str, str]], list[tuple[SellItem, Decimal]]]:
    """拆出一批可下架的 AssetId；缺少 AssetId 的物品直接回到上架流程。"""
    assets: list[dict[str, str]] = []
    missing: list[tuple[SellItem, Decimal]] = []
    for item, _, price in chunk:
        if item.asset_id:
            assets.append({"asset_id": item.asset_id})
        else:
            missing.append((item, price))
            print(f"  - {item.nickname} {item.hash_name} 缺少 AssetId，无法下架丢求购")
    return assets, missing


def _offshelf(client: ECOSteamClient, assets: list[dict[str, str]]) -> list[dict[str, Any]] | None:
    """批量下架；失败时返回 None，调用方保持原上架。"""
    try:
        return client.offshelf_goods(assets)
    except (ECOSteamAPIError, ValueError) as exc:
        print(f"[下架失败] {len(assets)} 件，保持原上架: {exc}")
        return None


def _offshelf_done(
    chunk: list[tuple[SellItem, Decimal, Decimal]],
    results: list[dict[str, Any]],
    still_listed: list[tuple[SellItem, Decimal]],
) -> list[tuple[SellItem, Decimal, Decimal]]:
    """按接口结果拆出已下架可丢求购的物品，其余记入 still_listed。"""
    done = {str(result.get("AssetId")) for result in results if result.get("IsSuccess") is True}
    reasons = {
        str(result.get("AssetId")): str(result.get("ErrorMsg") or "未知原因")
        for result in results
        if result.get("IsSuccess") is not True
    }
    ready: list[tuple[SellItem, Decimal, Decimal]] = []
    for item, bid, price in chunk:
        if not item.asset_id:
            continue
        if item.asset_id in done:
            ready.append((item, bid, price))
        else:
            still_listed.append((item, price))
            print(f"  - {item.nickname} {item.hash_name} 下架失败: {reasons.get(item.asset_id, '未返回结果')}")
    return ready


def _supply_ready(
    client: ECOSteamClient,
    ready: list[tuple[SellItem, Decimal, Decimal]],
) -> tuple[int, list[tuple[SellItem, Decimal]]]:
    """把已下架物品丢给求购单；失败的回退到重新上架。"""
    supplied = 0
    off_shelf: list[tuple[SellItem, Decimal]] = []
    for item, bid, price in ready:
        try:
            offer_to_purchase(client, item, bid)
            supplied += 1
            print(f"  - {item.nickname} 磨损 {item.wear:.8f}  已下架丢求购 {money(bid)}（合理价 {money(price)}）")
        except (ECOSteamAPIError, ValueError) as exc:
            off_shelf.append((item, price))
            print(f"  - {item.nickname} 磨损 {item.wear:.8f}  丢求购失败，改为重新上架: {exc}")
        time.sleep(REQUEST_INTERVAL)
    return supplied, off_shelf


def supply_on_sale(
    client: ECOSteamClient,
    pending: list[tuple[SellItem, Decimal, Decimal]],
) -> tuple[int, list[tuple[SellItem, Decimal]], list[tuple[SellItem, Decimal]]]:
    """在售物品下架后丢求购。
    pending 元素为 (物品, 求购价, 合理价)。返回 (成交件数,
    仍在上架需批量改价重新上架的物品, 已下架需重新上架的物品)。
    """
    if not pending:
        return 0, [], []

    ready: list[tuple[SellItem, Decimal, Decimal]] = []
    still_listed: list[tuple[SellItem, Decimal]] = []
    for offset in range(0, len(pending), MAX_BATCH_EDIT):
        chunk = pending[offset : offset + MAX_BATCH_EDIT]
        assets, missing = _chunk_assets(chunk)
        still_listed.extend(missing)
        if not assets:
            continue
        results = _offshelf(client, assets)
        if results is None:
            still_listed.extend((item, price) for item, _, price in chunk if item.asset_id)
            continue
        ready.extend(_offshelf_done(chunk, results, still_listed))
        if offset + MAX_BATCH_EDIT < len(pending):
            time.sleep(REQUEST_INTERVAL)

    supplied, off_shelf = _supply_ready(client, ready)
    return supplied, still_listed, off_shelf


# ---------------------------------------------------------------------------
# 6. 在售目标物品重新上架（沿用上架定价，批量改价）
# ---------------------------------------------------------------------------


def reprice_on_sale(
    client: ECOSteamClient,
    pending: list[tuple[SellItem, Decimal]],
    test_mode: bool,
) -> tuple[int, int]:
    """把在售目标物品的售价批量改为 decide_price 的结果，完成重新上架。

    返回 (成功件数, 失败件数)。测试模式不调用接口。
    """
    if not pending:
        return 0, 0
    if test_mode:
        return 0, 0

    done = failed = 0
    for offset in range(0, len(pending), MAX_BATCH_EDIT):
        chunk = pending[offset : offset + MAX_BATCH_EDIT]
        edits: list[dict[str, object]] = []
        valid: list[tuple[SellItem, Decimal]] = []
        for item, price in chunk:
            if not item.asset_id:
                failed += 1
                print(f"  - {item.nickname} {item.hash_name} 缺少 AssetId，无法重新上架")
                continue
            edits.append({"price": price, "asset_id": item.asset_id})
            valid.append((item, price))

        if not edits:
            continue
        try:
            client.batch_edit_published_prices(edits)
        except (ECOSteamAPIError, ValueError) as exc:
            failed += len(edits)
            print(f"[重新上架失败] {len(edits)} 件: {exc}")
            continue

        done += len(edits)
        for item, price in valid:
            print(f"  - {item.nickname} 磨损 {item.wear:.8f}  已重新上架 {money(price)}")
        if offset + MAX_BATCH_EDIT < len(pending):
            time.sleep(REQUEST_INTERVAL)
    return done, failed


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def _parse_test_mode(argv: list[str] | None) -> bool:
    parser = argparse.ArgumentParser(description="ECOSteam 目标库存自动上架、重新上架与丢求购")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="测试模式：不上架/不改价/不丢求购，包含冷却中物品")
    mode.add_argument("--live", action="store_true", help="真实上架/重新上架/丢求购")
    args = parser.parse_args(argv)
    return True if args.test else False if args.live else TEST_MODE


def _load_inventory(client: ECOSteamClient, test_mode: bool) -> tuple[list[SellItem], set[str]] | None:
    """读取账号与目标库存；没有可用账号时返回 None。"""
    targets = load_target_names()
    accounts = available_accounts(client)
    if not accounts:
        print("没有可用的 Steam 账号")
        return None
    time.sleep(REQUEST_INTERVAL)

    items, own_assets = collect_inventory(client, accounts, targets, test_mode)
    pending_count = sum(1 for item in items if item.status == STOCK_WAIT_PUBLISH)
    on_sale_count = len(items) - pending_count
    print(f"\n目标库存 {len(items)} 件（待上架 {pending_count}，在售 {on_sale_count}）")
    return items, own_assets


def _group_by_family(items: list[SellItem]) -> dict[str, list[SellItem]]:
    groups: dict[str, list[SellItem]] = {}
    for item in items:
        groups.setdefault(family_key(item.hash_name), []).append(item)
    return groups


@dataclass
class SellRun:
    """一轮上架 / 重新上架 / 丢求购的累计状态。"""

    client: ECOSteamClient
    test_mode: bool
    purchases: PurchaseBook
    published: int = 0
    relisted: int = 0
    supplied: int = 0
    skipped: int = 0
    failed: int = 0
    relist_planned: int = 0
    supply_planned: int = 0
    relist_pending: list[tuple[SellItem, Decimal]] = field(default_factory=list)
    supply_pending: list[tuple[SellItem, Decimal, Decimal]] = field(default_factory=list)

    def process_family(self, family: str, cache: MarketCache, items: list[SellItem]) -> None:
        print(f"\n===== {family} =====")
        for i in sorted(cache.intervals):
            slot = cache.intervals[i]
            print(f"  [{slot.start}, {slot.end})  最低价 {money(slot.price)}  在售 {slot.count}")
        for item in sorted(items, key=lambda x: x.wear):
            self.process_item(item, cache)

    def process_item(self, item: SellItem, cache: MarketCache) -> None:
        price, note = decide_price(cache, item.wear)
        cooling = "" if item.can_publish else f"  [冷却] {item.remark}"
        head = f"  - {item.nickname} 磨损 {item.wear:.8f}"
        if price is None:
            self.skipped += 1
            print(f"{head}  跳过: {note}{cooling}")
            return

        # 求购价高于当前区间合理价时，直接丢求购而不是上架/改价
        index = find_interval(cache.bounds, item.wear)
        bid = self.purchases.best_price(item, index, cache.bounds) if index is not None else None
        if bid is not None and bid > price and self._handle_bid(item, bid, price, head, cooling):
            return
        self._handle_listing(item, price, head, cooling)

    def _handle_bid(self, item: SellItem, bid: Decimal, price: Decimal, head: str, cooling: str) -> bool:
        """求购价更优时处理该物品；返回 True 表示已处理完。"""
        if self.test_mode:
            self.supply_planned += 1
            action = "拟下架后丢求购" if item.status == STOCK_ON_SALE else "拟丢求购"
            print(f"{head}  [测试] {action} {money(bid)}（合理价 {money(price)}）{cooling}")
            return True
        if item.status == STOCK_ON_SALE:
            self.supply_pending.append((item, bid, price))
            return True
        if not item.can_publish:
            return False
        try:
            offer_to_purchase(self.client, item, bid)
            self.supplied += 1
            print(f"{head}  已丢求购 {money(bid)}（合理价 {money(price)}）")
        except (ECOSteamAPIError, ValueError) as exc:
            print(f"{head}  丢求购失败，改为上架: {exc}")
            self._publish_after_offer(item, price, head)
        time.sleep(REQUEST_INTERVAL)
        return True

    def _publish_after_offer(self, item: SellItem, price: Decimal, head: str) -> None:
        try:
            self.client.publish_stock(price, stock_id=item.stock_id)
            self.published += 1
            print(f"{head}  已上架 {money(price)}")
        except ECOSteamAPIError as exc:
            self.failed += 1
            print(f"{head}  上架失败: {exc}")

    def _handle_listing(self, item: SellItem, price: Decimal, head: str, cooling: str) -> None:
        """按合理价上架；在售物品排队等待批量改价。"""
        if item.status == STOCK_ON_SALE:
            self.relist_planned += 1
            if self.test_mode:
                print(f"{head}  [测试] 拟重新上架 {money(price)}{cooling}")
            else:
                self.relist_pending.append((item, price))
            return
        if self.test_mode or not item.can_publish:
            print(f"{head}  [测试] 拟上架 {money(price)}{cooling}")
            return
        try:
            self.client.publish_stock(price, stock_id=item.stock_id)
            self.published += 1
            print(f"{head}  已上架 {money(price)}")
        except ECOSteamAPIError as exc:
            self.failed += 1
            print(f"{head}  上架失败: {exc}")
        time.sleep(REQUEST_INTERVAL)

    def finish(self) -> None:
        """执行延迟的下架丢求购与批量改价，并输出汇总。"""
        # 在售物品先下架再丢求购；下架/丢求购失败的回到上架流程
        sold, still_listed, off_shelf = supply_on_sale(self.client, self.supply_pending)
        self.supplied += sold
        self.relist_pending.extend(still_listed)

        relisted, relist_failed = reprice_on_sale(self.client, self.relist_pending, self.test_mode)
        self.relisted += relisted
        self.failed += relist_failed

        self._relist_off_shelf(off_shelf)
        self._print_summary()

    def _relist_off_shelf(self, off_shelf: list[tuple[SellItem, Decimal]]) -> None:
        for item, price in off_shelf:
            try:
                self.client.publish_stock(price, stock_id=item.stock_id)
                self.published += 1
                print(f"  - {item.nickname} 磨损 {item.wear:.8f}  已重新上架 {money(price)}")
            except ECOSteamAPIError as exc:
                self.failed += 1
                print(f"  - {item.nickname} 磨损 {item.wear:.8f}  重新上架失败: {exc}")
            time.sleep(REQUEST_INTERVAL)

    def _print_summary(self) -> None:
        if self.test_mode and (self.relist_planned or self.supply_planned):
            parts = []
            if self.relist_planned:
                parts.append(f"拟重新上架 {self.relist_planned} 件（未调用批量改价）")
            if self.supply_planned:
                parts.append(f"拟丢求购 {self.supply_planned} 件")
            print(f"\n[测试汇总] {'，'.join(parts)}")
        print(
            f"\n完成: 上架 {self.published}，重新上架 {self.relisted}，丢求购 {self.supplied}，"
            f"跳过 {self.skipped}，失败 {self.failed}"
        )


def main(argv: list[str] | None = None) -> int:
    test_mode = _parse_test_mode(argv)
    print(f"模式: {'测试（不上架/不改价/不丢求购，含冷却中物品）' if test_mode else '真实上架/重新上架/丢求购'}")

    client = ECOSteamClient.from_env(ENV_FILE)
    loaded = _load_inventory(client, test_mode)
    if loaded is None:
        return 1
    items, own_assets = loaded
    if not items:
        return 0

    caches = build_market_cache(client, items, own_assets)
    items_by_family = _group_by_family(items)
    run = SellRun(client, test_mode, PurchaseBook(client))
    for family in sorted(caches):
        run.process_family(family, caches[family], items_by_family.get(family, []))
    run.finish()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except ECOSteamAPIError as exc:
        print(f"[ECOSteam错误] {exc}")
        sys.exit(1)
