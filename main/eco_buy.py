"""
1.- 游戏、白名单、允许高于求购价的金额、单批上限、轮询/汇总间隔、
     批次核对等待时间、连续失败上限均为文件顶部常量，并可用命令行参数覆盖。
2. 每一轮 AutoBuy.run_round()：
   a. reconcile()：读取 pending_batches.json 中未核对批次，按 MerchantNo 分批调用
      query_order_status，把 OrderNum/OrderStateCode/OrderAmount 合并进批次。
      超过 resolve_after 仍查不到订单的批次视为空批；已付款（非未付款/已取消）的
      订单按 PurchaseId 汇总，delta = 撤单回补数 - 新成交数，用 PurchaseEdit 把求购单
      剩余数量调整 delta；数量扣到 0 时 PurchaseStop 撤单；原求购单已不存在且
      delta > 0 时，按批次记录的原求购价重新 PurchasePublish。
   b. fetch_my_orders()：分页读取自己的求购单（GetMyPurchaseList，按 GameId 分组）。
   c. StatusReporter.maybe_print()：按 summary_interval 打印进度条、剩余数量、
      待确认数量；空闲时每 10 分钟提醒一次。
   d. snipe()：过滤 State=1、白名单内、CurCount>0、未限制磨损/款式，且扣除
      待核对批次预占额度后仍有剩余量的求购单。按 GameId 批量取行情
      （BatchSearchSellingPrice，单次 ≤100 个名字），求购价从低到高处理：
      最低寄售价 ≤ 求购价 + price_step 时买入，买入数量 =
      min(剩余额度, batch_size, 主钱包余额 / 限价)。
      实盘先把批次写入 pending_batches.json 再调用 BuyByHashName；演练只打印拟买入。
      ECO 不会因主动扫货自动扣减求购单，因此实际成交由下一轮 reconcile 扣减。
3. 批次状态与额度预占：
   - 未核对批次按 max_count 预占求购数量，防止重复超买；
   - 已核对批次中非“未付款/已取消”的订单继续预占，直到扣减成功；
   - 业务错误（如 7005 商品不可购买）标记 verify，下一轮核对一次后释放额度；
     网络超时则保留预占，直到 resolve_after 到期或查到订单。
4. 持久化（仅实盘写入）：
   - snipe_history.json：已付款订单记录，按 OrderNum 去重；
   - pending_batches.json：待核对批次，进程重启后继续核对。
5. 退出：KeyboardInterrupt 正常退出；连续失败达到 max_failures（0=不退出）返回 1。

  python main/eco_buy.py                  # 按 TEST_MODE 运行
  python main/eco_buy.py --live           # 真实扫货
  python main/eco_buy.py --test           # 强制演练
  python main/eco_buy.py --live --once    # 实盘跑一轮
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
import time
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, TypeVar

# 本文件在 main/ 目录下，配置和 service 包都在项目根目录。
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from service.ecosteam import ECOSteamAPIError, ECOSteamClient  # noqa: E402

__version__ = "1.0.0"

log = logging.getLogger("eco_buy")

ENV_FILE = PROJECT_ROOT / "config" / ".env"
HISTORY_FILE = PROJECT_ROOT / "snipe_history.json"
STATE_FILE = PROJECT_ROOT / "pending_batches.json"

# 测试开关：True 时只读演练，不真实下单，也不写状态文件
TEST_MODE = True

# 业务默认值（原 config/auto_buy.json 的默认内容）
GAME_IDS: tuple[str, ...] = ("730",)
WHITELIST: frozenset[str] = frozenset()
PRICE_STEP = Decimal("0.01")
BATCH_SIZE = 50
INTERVAL = 1.0
SUMMARY_INTERVAL = 60.0
RESOLVE_AFTER = 120
MAX_FAILURES = 5

# 订单状态：7 未付款；3 已取消；6 交易成功；30 交易保护
UNPAID = 7
CANCELLED = 3
FINAL_STATES = frozenset({6, 30, CANCELLED})

T = TypeVar("T")


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def chunks(items: list[T], size: int) -> Iterable[list[T]]:
    """按固定大小切分列表（API 单次最多 100 个名字 / 商户号）。"""
    for start in range(0, len(items), size):
        yield items[start:start + size]


def group_by(items: Iterable[Mapping[str, Any]], key: str) -> dict[str, list[Any]]:
    grouped: dict[str, list[Any]] = {}
    for item in items:
        grouped.setdefault(item[key], []).append(item)
    return grouped


def as_decimal(value: Any, default: Decimal = Decimal(0)) -> Decimal:
    """尽量转成有限 Decimal；失败时返回 default。"""
    if value is None:
        return default
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return default
    return result if result.is_finite() else default


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def yuan(value: Decimal) -> str:
    return f"{value:.2f}"


def load_json(path: Path, default: Any) -> Any:
    """文件不存在或为空时返回 default；内容损坏时抛 RuntimeError。

    不静默吞掉损坏的历史/批次文件，避免覆盖后丢失交易记录。
    """
    try:
        text = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return default
    if not text:
        return default
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{path} 内容不是合法 JSON，请先修复或删除: {exc}") from exc


def write_json(path: Path, data: Any) -> None:
    """先写临时文件再原子替换。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    tmp.replace(path)


# ---------------------------------------------------------------------------
# 运行配置
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Settings:
    """一次运行的全部配置。"""

    live: bool = False
    game_ids: tuple[str, ...] = GAME_IDS
    whitelist: frozenset[str] = WHITELIST
    price_step: Decimal = PRICE_STEP
    batch_size: int = BATCH_SIZE
    interval: float = INTERVAL
    summary_interval: float = SUMMARY_INTERVAL
    resolve_after: int = RESOLVE_AFTER
    max_failures: int = MAX_FAILURES


def _game_ids(value: list[str] | None) -> tuple[str, ...]:
    items = value or list(GAME_IDS)
    result = tuple(str(item).strip() for item in items if str(item).strip())
    if not result:
        raise ValueError("game_ids 必须是非空数组")
    return result


def _whitelist(value: str | None) -> frozenset[str]:
    if value is None:
        return WHITELIST
    return frozenset(item.strip() for item in value.split(",") if item.strip())


def _price_step(value: Decimal | None) -> Decimal:
    try:
        step = PRICE_STEP if value is None else Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"price_step 无效: {value}") from exc
    if not step.is_finite() or step < 0 or step != step.quantize(Decimal("0.01")):
        raise ValueError("price_step 必须是非负且最多两位小数")
    return step


def _positive_int(name: str, value: Any) -> int:
    result = as_int(value, -1)
    if result < 1:
        raise ValueError(f"{name} 必须是正整数")
    return result


def _non_negative_int(name: str, value: Any) -> int:
    result = as_int(value, -1)
    if result < 0:
        raise ValueError(f"{name} 必须是非负整数")
    return result


def _positive_float(name: str, value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是正数") from exc
    if result <= 0:
        raise ValueError(f"{name} 必须是正数")
    return result


def _non_negative_float(name: str, value: Any) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} 必须是非负数") from exc
    if result < 0:
        raise ValueError(f"{name} 必须是非负数")
    return result


def build_settings(args: argparse.Namespace) -> Settings:
    """合并内置默认值和命令行参数（命令行非 None 时优先）。"""
    live = False if args.test else True if args.live else not TEST_MODE
    return Settings(
        live=live,
        game_ids=_game_ids(args.game_ids),
        whitelist=_whitelist(args.whitelist),
        price_step=_price_step(args.price_step),
        batch_size=BATCH_SIZE if args.batch_size is None else _positive_int("batch_size", args.batch_size),
        interval=INTERVAL if args.interval is None else _positive_float("interval", args.interval),
        summary_interval=(
            SUMMARY_INTERVAL
            if args.summary_interval is None
            else _non_negative_float("summary_interval", args.summary_interval)
        ),
        resolve_after=(
            RESOLVE_AFTER
            if args.resolve_after is None
            else _non_negative_int("resolve_after", args.resolve_after)
        ),
        max_failures=(
            MAX_FAILURES
            if args.max_failures is None
            else _non_negative_int("max_failures", args.max_failures)
        ),
    )


# ---------------------------------------------------------------------------
# 求购单、市场行情和 Steam 绑定账号查询
# ---------------------------------------------------------------------------

def normalise_order(
    raw: Mapping[str, Any], game_id: str
) -> dict[str, Any] | None:
    """接口数据进入内部逻辑前只转换一次；缺少 PurchaseId 的行无法跟踪，丢弃。"""
    purchase_id = str(raw.get("PurchaseId") or "")
    if not purchase_id:
        return None
    return {
        **raw,
        "PurchaseId": purchase_id,
        "GameId": str(raw.get("GameId") or game_id),
        "HashName": str(raw.get("HashName") or ""),
        "State": as_int(raw.get("State"), -1),
        "CurCount": as_int(raw.get("CurCount"), 0),
        "TotalCount": as_int(raw.get("TotalCount") or raw.get("Count"), 0),
        "UnitPrice": as_decimal(raw.get("UnitPrice")),
        "SteamId": str(raw.get("SteamId") or ""),
        "WearMin": as_decimal(raw.get("WearMin"), Decimal(-1)),
        "WearMax": as_decimal(raw.get("WearMax"), Decimal(-1)),
        "Style": as_int(raw.get("Style"), 0),
    }


def fetch_my_orders(
    client: ECOSteamClient, game_ids: Iterable[str]
) -> list[dict[str, Any]]:
    """分页读取自己发布的全部求购单，并转成内部字段类型。"""
    orders: list[dict[str, Any]] = []
    for game_id in game_ids:
        page_index = 1
        while True:
            page = client.list_my_purchase_goods(
                game_id=game_id, page_index=page_index, page_size=100
            )
            for item in page.items:
                order = normalise_order(item, game_id)
                if order is not None:
                    orders.append(order)
            if page_index * page.page_size >= page.total_record or not page.items:
                break
            page_index += 1
    return orders


def fetch_purchase(
    client: ECOSteamClient, purchase_id: str, game_id: str
) -> dict[str, Any] | None:
    """按 PurchaseId 精确读取一张求购单；已撤单/不存在时返回 None。"""
    page = client.list_my_purchase_goods(
        game_id=game_id, purchase_id=purchase_id, page_size=100
    )
    return next(
        (
            dict(item)
            for item in page.items
            if str(item.get("PurchaseId")) == purchase_id
        ),
        None,
    )


def trade_link_for(
    client: ECOSteamClient, cache: dict[str, str], steam_id: str
) -> str:
    """查询并缓存 Steam 账号绑定的 Trade URL。"""
    if not steam_id:
        raise ECOSteamAPIError("求购单缺少 SteamId，无法获取 Trade URL")
    link = cache.get(steam_id)
    if link is None:
        accounts = client.list_bound_steam_accounts(steam_id=steam_id).items
        account = next((item for item in accounts if item.steam_id == steam_id), None)
        if account is None or not account.trade_link:
            raise ECOSteamAPIError(f"Steam 账号 {steam_id} 未绑定 Trade URL")
        link = cache[steam_id] = account.trade_link
    return link


def is_restricted(bid: Mapping[str, Any]) -> bool:
    """BuyByHashName 无法遵守磨损 / 款式限制，这类求购单不主动扫货。"""
    return bid["WearMin"] > 0 or 0 < bid["WearMax"] < 1 or bid["Style"] != 0


# ---------------------------------------------------------------------------
# 批次状态模型、核对规则和额度计算
# ---------------------------------------------------------------------------

def normalise_batch(raw: Mapping[str, Any]) -> dict[str, Any]:
    """把 pending_batches.json 里的一条记录补全为稳定结构。"""
    orders = raw.get("orders")
    if not isinstance(orders, dict):
        orders = {}
    return {
        "merchant_no": str(raw.get("merchant_no") or ""),
        "purchase_id": str(raw.get("purchase_id") or ""),
        "steam_id": str(raw.get("steam_id") or ""),
        "game_id": str(raw.get("game_id") or "730"),
        "hash_name": str(raw.get("hash_name") or ""),
        "unit_price": str(raw.get("unit_price") or "0"),
        "max_price": str(raw.get("max_price") or "0"),
        "max_count": as_int(raw.get("max_count"), 0),
        "created_at": as_int(raw.get("created_at"), 0),
        "resolved": bool(raw.get("resolved")),
        "verify": bool(raw.get("verify")),
        "orders": {
            str(order_num): {
                "state": record.get("state"),
                "amount": str(record.get("amount") or "0"),
                "reserved": bool(record.get("reserved")),
                "refilled": bool(record.get("refilled")),
                "recorded": bool(record.get("recorded")),
            }
            for order_num, record in orders.items()
            if isinstance(record, dict)
        },
    }


def needs_status(batch: Mapping[str, Any]) -> bool:
    """该批次是否还需要查询订单状态。"""
    if batch.get("verify") or not batch.get("resolved"):
        return True
    return any(
        record.get("state") not in FINAL_STATES
        for record in batch["orders"].values()
    )


def batch_done(batch: Mapping[str, Any]) -> bool:
    """结果已确认、且所有订单都到终态，可以从状态文件里移除。"""
    return (
        bool(batch.get("resolved"))
        and not batch.get("verify")
        and all(
            record.get("state") in FINAL_STATES
            for record in batch["orders"].values()
        )
    )


def pending_count(batches: list[Mapping[str, Any]], purchase_id: str) -> int:
    """未核对批次最多可能买到的件数（控制台“待确认”）。"""
    return sum(
        batch["max_count"]
        for batch in batches
        if batch["purchase_id"] == purchase_id and not batch["resolved"]
    )


def held_count(batches: list[Mapping[str, Any]], purchase_id: str) -> int:
    """已被本程序买入、但还未体现在 CurCount 里的件数。
    未核对的批次按 max_count 预占；已查到成交但扣减求购数量失败的单子继续预占，避免下轮重复超买。
    """
    held = 0
    for batch in batches:
        if batch["purchase_id"] != purchase_id:
            continue
        if not batch["resolved"]:
            held += batch["max_count"]
        else:
            held += sum(
                1
                for record in batch["orders"].values()
                if record.get("state") not in (UNPAID, CANCELLED)
                and not record.get("reserved")
            )
    return held


def merge_status(batch: dict[str, Any], status: Mapping[str, Any]) -> bool:
    """把 query_order_status 返回的一单合并进批次，返回是否有变化。"""
    order_num = str(status.get("OrderNum") or "")
    if not order_num:
        return False
    record = batch["orders"].setdefault(
        order_num,
        {"state": None, "amount": "0", "reserved": False, "refilled": False, "recorded": False},
    )
    changed = False
    state = as_int(status.get("OrderStateCode"), -1)
    if record.get("state") != state:
        record["state"] = state
        changed = True
    if status.get("OrderAmount") is not None:
        amount = str(as_decimal(status.get("OrderAmount")))
        if record.get("amount") != amount:
            record["amount"] = amount
            changed = True
    return changed


# ---------------------------------------------------------------------------
# snipe_history.json 与 pending_batches.json 的持久化
# ---------------------------------------------------------------------------

class BatchStore:
    """扫货批次状态；演练模式只读不写。"""

    def __init__(self, path: Path, *, live: bool) -> None:
        self.path = Path(path)
        self.live = live
        raw = load_json(self.path, {"batches": []})
        batches = raw.get("batches", []) if isinstance(raw, dict) else raw
        if not isinstance(batches, list):
            raise RuntimeError(f"{self.path} 格式不正确，应包含 batches 数组")
        self.batches: list[dict[str, Any]] = [
            batch
            for batch in (
                normalise_batch(item) for item in batches if isinstance(item, dict)
            )
            if batch["merchant_no"] and batch["purchase_id"]
        ]

    def save(self) -> None:
        if self.live:
            write_json(self.path, {"version": 1, "batches": self.batches})


class HistoryStore:
    """成交记录；按 order_num 去重，演练模式不落盘。"""

    def __init__(self, path: Path, *, live: bool) -> None:
        self.path = Path(path)
        self.live = live
        data = load_json(self.path, [])
        if not isinstance(data, list):
            raise RuntimeError(f"{self.path} 应为 JSON 数组")
        self.entries: list[dict[str, Any]] = [
            item for item in data if isinstance(item, dict)
        ]
        self._order_nums = {
            str(item["order_num"]) for item in self.entries if item.get("order_num")
        }
        self._dirty = False

    def add(self, entry: dict[str, Any]) -> None:
        order_num = entry["order_num"]
        if order_num in self._order_nums:
            return
        self._order_nums.add(order_num)
        if not self.live:
            return
        self.entries.append(entry)
        self._dirty = True

    def flush(self) -> None:
        if self.live and self._dirty:
            write_json(self.path, self.entries)
            self._dirty = False


# ---------------------------------------------------------------------------
# 周期性控制台汇总
# ---------------------------------------------------------------------------

class StatusReporter:
    """按 summary_interval 打印求购进度，空闲时每 10 分钟提醒一次。"""

    def __init__(
        self, *, live: bool, whitelist: Iterable[str], interval: float
    ) -> None:
        self.live = live
        self.whitelist: set[str] = set(whitelist)
        self.interval = interval
        self._last = 0.0
        self._last_idle = 0.0

    def maybe_print(
        self,
        orders: list[Mapping[str, Any]],
        batches: list[Mapping[str, Any]],
    ) -> None:
        now = time.time()
        if now - self._last < self.interval:
            return
        self._last = now

        visible = [
            order
            for order in orders
            if not self.whitelist or order["HashName"] in self.whitelist
        ]
        if not visible:
            if now - self._last_idle > 600:
                print("💤 当前无活跃求购任务")
                self._last_idle = now
            return

        states = {0: "暂停", 1: "求购中", 2: "离线"}
        print("\n" + "=" * 78)
        print(
            f"📊 实时状态汇总 [{time.strftime('%H:%M:%S')}]"
            + ("" if self.live else "（演练）")
        )
        for order in sorted(visible, key=lambda item: item["HashName"]):
            total = order["TotalCount"]
            remaining = order["CurCount"]
            bought = max(total - remaining, 0)
            pending = pending_count(batches, order["PurchaseId"])
            filled = min(10, int(bought / total * 10)) if total else 0
            bar = "█" * filled + "░" * (10 - filled)
            state = states.get(order["State"], f"状态{order['State']}")
            print(
                f"{order['HashName']} | {state} {bar} {bought}/{total}"
                f" | 剩余 {remaining} | 待确认 {pending}"
                f" | 求购价 {yuan(order['UnitPrice'])}"
            )
        print("=" * 78 + "\n")


# ---------------------------------------------------------------------------
# 扫货与求购数量核对的核心逻辑
# ---------------------------------------------------------------------------

class AutoBuy:
    """监控自己的 ECO 求购单，并在寄售价 ≤ 求购价 + step 时主动买入。

    每个 BuyByHashName 请求记为一个批次，以 MerchantNo 为准落盘；即使请求
    超时失败，下一轮也会通过 query_order_status 核对实际成交，再扣减求购
    数量，避免重复购买。求购数量被扣到 0 时自动撤单；已扣减的订单后来被
    卖家取消，会把数量加回（原求购单已不在则按原价重新发布）。
    """

    def __init__(
        self,
        client: ECOSteamClient,
        settings: Settings,
        *,
        history_file: Path = HISTORY_FILE,
        state_file: Path = STATE_FILE,
    ) -> None:
        self.client = client
        self.settings = settings
        self.live = settings.live
        self.game_ids = settings.game_ids
        self.whitelist = settings.whitelist
        self.batch_size = settings.batch_size
        self.price_step = settings.price_step
        self.resolve_after = settings.resolve_after

        self.store = BatchStore(state_file, live=settings.live)
        self.history = HistoryStore(history_file, live=settings.live)
        self.reporter = StatusReporter(
            live=settings.live,
            whitelist=settings.whitelist,
            interval=settings.summary_interval,
        )
        self._trade_links: dict[str, str] = {}
        self._stopped: set[str] = set()

    @property
    def batches(self) -> list[dict[str, Any]]:
        return self.store.batches

    # ------------------------------------------------------------------ 主循环

    def run_round(self) -> None:
        """核对上一轮批次 → 读取求购单 → 汇总 → 扫货。"""
        self.reconcile()
        orders = fetch_my_orders(self.client, self.game_ids)
        self.reporter.maybe_print(orders, self.batches)
        self.snipe(orders)

    def close(self) -> None:
        self.store.save()
        self.history.flush()

    # ---------------------------------------------------------------- 扫货逻辑

    def snipe(self, orders: list[dict[str, Any]]) -> None:
        """对满足条件的求购单提交 BuyByHashName 批次。"""
        active = self._active_orders(orders)
        if not active:
            return

        budget = self.client.get_wallet_balance().money
        for game_id, game_orders in group_by(active, "GameId").items():
            market = self._market_for(game_orders, game_id)
            for order in sorted(game_orders, key=lambda item: item["UnitPrice"]):
                budget = self._try_buy(order, market, budget)

    def _active_orders(self, orders: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """筛出可扫货的求购单；已买满的直接撤单。"""
        active: list[dict[str, Any]] = []
        for order in orders:
            if order["State"] != 1:
                continue
            purchase_id = order["PurchaseId"]
            if self.whitelist and order["HashName"] not in self.whitelist:
                continue
            if order["CurCount"] <= 0:
                self._stop_fulfilled(order)
                continue
            if is_restricted(order):
                log.debug(
                    "%s（%s）限制了磨损/款式，跳过",
                    order["HashName"], purchase_id,
                )
                continue
            held = held_count(self.batches, purchase_id)
            if order["CurCount"] - held <= 0:
                log.debug(
                    "%s（%s）剩余额度 %s 已被待核对批次预占，稍后继续",
                    order["HashName"], purchase_id, held,
                )
                continue
            active.append(order)
        return active

    def _market_for(
        self, game_orders: list[dict[str, Any]], game_id: str
    ) -> dict[str, dict[str, Any]]:
        """批量取一组求购单的行情（接口单次最多 100 个名字）。"""
        names = sorted({order["HashName"] for order in game_orders})
        market: dict[str, dict[str, Any]] = {}
        for chunk in chunks(names, 100):
            market.update(self.client.get_market_prices(chunk, game_id=game_id))
        return market

    def _try_buy(
        self,
        order: dict[str, Any],
        market: Mapping[str, dict[str, Any]],
        budget: Decimal,
    ) -> Decimal:
        """对一张求购单比价，能买则买一批，返回扣减后的钱包预算。"""
        name = order["HashName"]
        info = market.get(name)
        lowest = as_decimal(info.get("MinPrice")) if info else Decimal(0)
        if lowest <= 0:
            return budget

        unit_price = order["UnitPrice"]
        if unit_price <= 0:
            log.warning("%s | 求购价无效（%s），跳过", name, unit_price)
            return budget
        target = (unit_price + self.price_step).quantize(Decimal("0.01"))
        if lowest > target:
            log.debug("%s | 最低售价 %s > 目标价 %s", name, lowest, target)
            return budget

        highest_bid = as_decimal(info.get("QGMaxPrice"))
        if highest_bid > unit_price:
            log.debug(
                "%s | 求购价 %s 低于市场最高求购 %s",
                name, unit_price, highest_bid,
            )

        count = self._buy_count(order, target, budget)
        if count < 1:
            log.debug("%s | 主钱包余额不足，跳过（余额 %s）", name, budget)
            return budget
        if not self.live:
            log.info(
                "[dry run] 将买入 %s x%d，限价 ≤ %s（最低寄售 %s，求购 %s）",
                name, count, target, lowest, unit_price,
            )
            return budget - count * target
        return self._buy_live(order, target, count, budget)

    def _buy_count(
        self, order: Mapping[str, Any], target: Decimal, budget: Decimal
    ) -> int:
        """本次最多买几件：剩余额度、单批上限和钱包余额取最小。"""
        remaining = order["CurCount"] - held_count(
            self.batches, order["PurchaseId"]
        )
        return min(remaining, self.batch_size, int(budget / target))

    def _buy_live(
        self,
        order: Mapping[str, Any],
        target: Decimal,
        count: int,
        budget: Decimal,
    ) -> Decimal:
        """实盘提交一批 BuyByHashName；先落盘批次再下单。"""
        name = order["HashName"]
        purchase_id = order["PurchaseId"]
        steam_id = order["SteamId"]
        try:
            trade_link = trade_link_for(
                self.client, self._trade_links, steam_id
            )
        except ECOSteamAPIError as exc:
            log.warning("%s | 获取 Trade URL 失败: %s", name, exc)
            return budget

        merchant_no = f"AB{int(time.time())}{uuid.uuid4().hex[:16]}"
        batch = {
            "merchant_no": merchant_no,
            "purchase_id": purchase_id,
            "steam_id": steam_id,
            "game_id": order["GameId"],
            "hash_name": name,
            "unit_price": str(order["UnitPrice"]),
            "max_price": str(target),
            "max_count": count,
            "created_at": int(time.time()),
            "resolved": False,
            "verify": False,
            "orders": {},
        }
        # 先落盘再下单：即使请求超时，重启后也能按 MerchantNo 核对。
        self.batches.append(batch)
        self.store.save()

        try:
            result = self.client.buy_by_hash_name(
                name, target, count, trade_link, merchant_no,
                game_id=order["GameId"],
            )
            paid = result.get("PaymentPrice")
            log.info(
                "✨ 已提交扫货 %s x%d ≤ %s，批次 %s%s",
                name, count, target, merchant_no,
                f"，支付 {as_decimal(paid)}" if paid is not None else "",
            )
        except ECOSteamAPIError as exc:
            log.warning(
                "批次 %s（%s x%d ≤ %s）结果待核对: %s",
                merchant_no, name, count, target, exc,
            )
            if exc.result_code is not None:
                # 业务错误（最常见的是 7005 已无可买寄售）：释放预占额度，
                # 但下轮仍按 MerchantNo 核对一次，避免漏算已创建的订单。
                batch["resolved"] = True
                batch["verify"] = True
                self.store.save()
        return budget - count * target

    def _stop_fulfilled(self, order: Mapping[str, Any]) -> None:
        """求购数量已买满，撤单（正常情况下 ECO 也会自动结束）。"""
        purchase_id = order["PurchaseId"]
        if purchase_id in self._stopped:
            return
        self._stopped.add(purchase_id)
        if not self.live:
            log.info("[dry run] 求购 %s %s 已满，将撤单", purchase_id, order["HashName"])
            return
        try:
            self.client.stop_purchase(purchase_id)
            log.info("求购 %s %s 已满，自动撤单", purchase_id, order["HashName"])
        except ECOSteamAPIError as exc:
            self._stopped.discard(purchase_id)
            log.warning("撤销求购 %s 失败: %s", purchase_id, exc)

    # ---------------------------------------------------------------- 批次核对

    def reconcile(self) -> None:
        """查询批次订单状态，按已付款 / 已取消调整对应求购数量。"""
        dirty = self._refresh_batches(int(time.time()))

        for purchase_id, group in self._collect_adjustments().items():
            dirty = self._apply_adjustments(purchase_id, group) or dirty

        kept = [batch for batch in self.batches if not batch_done(batch)]
        if len(kept) != len(self.batches):
            self.store.batches[:] = kept
            dirty = True

        if dirty:
            self.store.save()
        self.history.flush()

    def _refresh_batches(self, now: int) -> bool:
        """按 MerchantNo 查询待核对批次，把结果合并回批次。"""
        dirty = False
        pending = [batch for batch in self.batches if needs_status(batch)]
        for game_id, batches in group_by(pending, "game_id").items():
            for chunk in chunks(batches, 100):
                statuses = self._query_statuses(game_id, chunk)
                if statuses is None:
                    continue
                by_merchant: dict[str, list[dict[str, Any]]] = {}
                for status in statuses:
                    by_merchant.setdefault(
                        str(status.get("MerchantNo") or ""), []
                    ).append(status)
                for batch in chunk:
                    found = by_merchant.get(batch["merchant_no"], [])
                    if self._merge_batch_status(batch, found, now):
                        dirty = True
        return dirty

    def _query_statuses(
        self, game_id: str, chunk: list[dict[str, Any]]
    ) -> list[dict[str, Any]] | None:
        """查询一批批次的订单状态；接口失败时返回 None（本批下轮再查）。"""
        try:
            return self.client.query_order_status(
                merchant_nos=[batch["merchant_no"] for batch in chunk],
                game_id=game_id,
            )
        except ECOSteamAPIError as exc:
            log.warning("查询批次状态失败（游戏 %s）: %s", game_id, exc)
            return None

    def _merge_batch_status(
        self,
        batch: dict[str, Any],
        statuses: list[dict[str, Any]],
        now: int,
    ) -> bool:
        """合并一批订单状态，返回批次是否有变化。"""
        dirty = False
        for status in statuses:
            if merge_status(batch, status):
                dirty = True
        if batch["verify"]:
            batch["verify"] = False
            dirty = True
        if not batch["resolved"] and (
            statuses or now - batch["created_at"] >= self.resolve_after
        ):
            batch["resolved"] = True
            dirty = True
        return dirty

    def _collect_adjustments(self) -> dict[str, dict[str, Any]]:
        """按 PurchaseId 汇总本轮的成交 / 撤单回补记录。"""
        groups: dict[str, dict[str, Any]] = {}
        for batch in self.batches:
            for order_num, record in batch["orders"].items():
                state = record.get("state")
                if state is None:
                    continue
                if not record.get("reserved") and state not in (UNPAID, CANCELLED):
                    group = self._adjustment_group(groups, batch)
                    group["reserve"].append((batch, order_num))
                    group["record"].append((batch, order_num, record))
                elif record.get("reserved") and not record.get("refilled") and state == CANCELLED:
                    self._adjustment_group(groups, batch)["refill"].append(
                        (batch, order_num)
                    )
        return groups

    @staticmethod
    def _adjustment_group(
        groups: dict[str, dict[str, Any]], batch: Mapping[str, Any]
    ) -> dict[str, Any]:
        return groups.setdefault(
            batch["purchase_id"],
            {"batch": batch, "reserve": [], "refill": [], "record": []},
        )

    def _apply_adjustments(self, purchase_id: str, group: dict[str, Any]) -> bool:
        """按成交 / 回补数量调整求购单，返回是否改动了状态文件。"""
        reserve, refill = group["reserve"], group["refill"]
        delta = len(refill) - len(reserve)
        for batch, order_num, record in group["record"]:
            self._record_order(batch, order_num, record)

        if delta == 0 or not self.live:
            if delta != 0:
                log.info(
                    "[dry run] 求购 %s 数量将 %+d（新成交 %d，撤单回补 %d）",
                    purchase_id, delta, len(reserve), len(refill),
                )
            self._mark_adjusted(reserve, refill)
            return True

        try:
            new_id = self._adjust_purchase(purchase_id, delta, group["batch"])
        except ECOSteamAPIError as exc:
            log.warning("调整求购 %s 数量失败，下轮重试: %s", purchase_id, exc)
            return False

        self._mark_adjusted(reserve, refill)
        if new_id != purchase_id:
            self._replace_purchase_id(purchase_id, new_id)
        return True

    @staticmethod
    def _mark_adjusted(
        reserve: list[tuple[dict[str, Any], str]],
        refill: list[tuple[dict[str, Any], str]],
    ) -> None:
        for batch, order_num in reserve:
            batch["orders"][order_num]["reserved"] = True
        for batch, order_num in refill:
            batch["orders"][order_num]["refilled"] = True

    def _adjust_purchase(
        self, purchase_id: str, delta: int, batch: Mapping[str, Any]
    ) -> str:
        """把求购单的剩余数量调整 delta，必要时撤单或按原价重新发布。"""
        current = fetch_purchase(self.client, purchase_id, batch["game_id"])
        if current is not None:
            count = as_int(current.get("CurCount"), 0) + delta
            if count >= 1:
                self.client.edit_purchase(current, count)
                log.info(
                    "求购 %s %s 数量 %s -> %d",
                    purchase_id, batch["hash_name"], current.get("CurCount"), count,
                )
            else:
                self.client.stop_purchase(purchase_id)
                log.info("求购 %s %s 已满，自动撤单", purchase_id, batch["hash_name"])
            return purchase_id

        if delta > 0:
            published = self.client.publish_purchase(
                batch["hash_name"],
                Decimal(batch["unit_price"]),
                delta,
                game_id=batch["game_id"],
                steam_id=batch["steam_id"],
            )
            new_id = str(published["PurchaseId"])
            log.info(
                "求购 %s 已不存在，按原价 %s 重新发布为 %s x%d",
                purchase_id, batch["unit_price"], new_id, delta,
            )
            return new_id

        log.debug("求购 %s 已不存在，跳过数量 %+d", purchase_id, delta)
        return purchase_id

    def _replace_purchase_id(self, old_id: str, new_id: str) -> None:
        for batch in self.batches:
            if batch["purchase_id"] == old_id:
                batch["purchase_id"] = new_id

    def _record_order(
        self, batch: Mapping[str, Any], order_num: str, record: dict[str, Any]
    ) -> None:
        """把已付款的订单写入 snipe_history.json（每单只记一次）。"""
        if record.get("recorded"):
            return
        record["recorded"] = True
        self.history.add(
            {
                "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
                "order_num": order_num,
                "item_name": batch["hash_name"],
                "purchase_id": batch["purchase_id"],
                "merchant_no": batch["merchant_no"],
                "amount": record.get("amount"),
                "steam_id": batch["steam_id"],
                "game_id": batch["game_id"],
                "state": record.get("state"),
            }
        )


# ---------------------------------------------------------------------------
# 命令行入口
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="按 ECO 求购单自动扫货：最低卖价 ≤ 求购价 + price_step 时直接买入。",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--test", action="store_true", help="测试模式：只读演练，不下单、不写状态文件")
    mode.add_argument("--live", action="store_true", help="真实下单 / 调整求购")
    parser.add_argument("--once", action="store_true", help="只跑一轮就退出")
    parser.add_argument("--env", type=Path, default=ENV_FILE, help="ECOSteam 凭据文件")
    parser.add_argument("--interval", type=float, help="每轮间隔秒数（覆盖文件顶部常量）")
    parser.add_argument("--summary-interval", type=float, help="状态汇总间隔秒数")
    parser.add_argument("--batch-size", type=int, help="单次 BuyByHashName 最多买几件")
    parser.add_argument("--price-step", type=Decimal, help="高于求购价多少以内可买")
    parser.add_argument("--game-id", action="append", dest="game_ids", help="可重复；默认 730")
    parser.add_argument("--whitelist", help="逗号分隔的物品名；传空字符串表示全部")
    parser.add_argument("--resolve-after", type=int, help="批次多久查不到订单即视为空批")
    parser.add_argument("--max-failures", type=int, help="连续失败多少次后退出，0 表示不退出")
    parser.add_argument("-v", "--verbose", action="store_true", help="输出每次比价的调试日志")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        settings = build_settings(args)
    except ValueError as exc:
        parser.error(str(exc))

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    log.info(
        "模式: %s",
        "实盘 LIVE" if settings.live else "演练（只读，不会下单；确认后加 --live）",
    )
    log.info(
        "配置: 游戏 %s | 白名单 %s | 单批上限 %d | 加价 %s | 轮询 %.1fs",
        ",".join(settings.game_ids),
        ",".join(sorted(settings.whitelist)) or "全部",
        settings.batch_size,
        settings.price_step,
        settings.interval,
    )

    try:
        client = ECOSteamClient.from_env(args.env)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    try:
        auto = AutoBuy(client, settings)
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))

    failures = 0
    try:
        while True:
            try:
                auto.run_round()
                failures = 0
            except (ECOSteamAPIError, OSError) as exc:
                failures += 1
                log.warning("本轮失败（连续 %d 次）: %s", failures, exc)
                if args.once or (
                    settings.max_failures and failures >= settings.max_failures
                ):
                    return 1
            if args.once:
                return 0
            time.sleep(settings.interval)
    except KeyboardInterrupt:
        log.info("收到中断，退出")
        return 0
    finally:
        auto.close()


if __name__ == "__main__":
    sys.exit(main())
