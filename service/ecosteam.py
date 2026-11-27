"""Client for the ECOSteam Open Platform API."""

from __future__ import annotations

import base64
import gzip
import json
import os
import time
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding


class ECOSteamAPIError(RuntimeError):
    """Raised when ECOSteam rejects a request or returns an invalid response."""

    def __init__(self, message: str, *, result_code: Optional[str] = None) -> None:
        super().__init__(message)
        self.result_code = result_code


@dataclass(frozen=True)
class WalletBalance:
    username: Optional[str]
    money: Decimal
    locked_money: Decimal
    purchase_money: Decimal
    purchase_frozen_money: Decimal
    pending_settlement_money: Decimal


@dataclass(frozen=True)
class BoundSteamAccount:
    steam_id: str
    trade_link: str
    nickname: Optional[str]
    account_status: Optional[int]
    is_hidden: Optional[bool]
    group_name: Optional[str]
    inventory_status: Optional[str]


@dataclass(frozen=True)
class PagedResult:
    page_index: int
    page_size: int
    total_record: int
    items: List[Any]


@dataclass(frozen=True)
class WearFloorPrice:
    hash_name: str
    start_wear: Decimal
    end_wear: Decimal
    price: Optional[Decimal]
    goods_num: Optional[str]
    paint_wear: Optional[Decimal]
    listing_count: int


class ECOSteamClient:
    """Small signed client for ECOSteam's merchant API."""

    DEFAULT_BASE_URL = "https://openapi.ecosteam.cn"
    WALLET_BALANCE_PATH = "/Api/Merchant/GetTotalMoney"
    BOUND_STEAM_ACCOUNTS_PATH = "/Api/Merchant/QuerySteamAccountPageList"
    STEAM_INVENTORY_PATH = "/Api/Selling/QueryStock"
    PUBLISH_STOCK_PATH = "/Api/Selling/PublishStock"
    MY_SELL_GOODS_PATH = "/Api/Selling/GetSellGoodsList"
    GOODS_PUBLISHED_BATCH_EDIT_PATH = "/Api/Selling/GoodsPublishedBatchEdit"
    OFFSHELF_GOODS_PATH = "/Api/Selling/OffshelfGoods"
    SELL_GOODS_PATH = "/Api/Market/SellGoodsList"
    PURCHASE_GOODS_PATH = "/Api/Market/GetPurchaseList"
    MY_PURCHASE_GOODS_PATH = "/Api/open/purchase/GetMyPurchaseList"
    PURCHASE_SALE_SUPPLY_PATH = "/Api/open/purchase/PurchaseSaleSupply"
    PUBLISH_PURCHASE_PATH = "/Api/open/purchase/PurchasePublish"
    BUYER_ORDERS_PATH = "/Api/open/order/BuyerOrderList"
    BUYER_ORDER_DETAIL_PATH = "/Api/open/order/OrderDetailsInfo"
    SELLER_ORDERS_PATH = "/Api/open/order/SellerOrderList"
    SELLER_ORDER_DETAIL_PATH = "/Api/open/order/SellerOrderDetail"
    BUY_BY_HASH_NAME_PATH = "/Api/open/buy/BuyByHashName"
    BATCH_SELLING_PRICE_PATH = "/Api/Market/BatchSearchSellingPrice"
    ORDER_STATUS_PATH = "/Api/open/order/OrderStatusQuery"
    EDIT_PURCHASE_PATH = "/Api/open/purchase/PurchaseEdit"
    STOP_PURCHASE_PATH = "/Api/open/purchase/PurchaseStop"
    ORDER_TIMEZONE = timezone(timedelta(hours=8))
    MAX_ORDER_QUERY_SPAN = timedelta(days=31)

    def __init__(
        self,
        partner_id: str,
        private_key: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 15.0,
    ) -> None:
        if not partner_id.strip():
            raise ValueError("partner_id must not be empty")
        if not private_key.strip():
            raise ValueError("private_key must not be empty")

        self.partner_id = partner_id.strip()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._private_key = self._load_private_key(private_key)

    @classmethod
    def from_env(cls, env_file: Union[str, Path] = ".env") -> "ECOSteamClient":
        """Create a client from a dotenv file and/or process environment."""
        file_values = _read_dotenv(Path(env_file))

        def setting(name: str, default: Optional[str] = None) -> Optional[str]:
            return os.environ.get(name, file_values.get(name, default))

        partner_id = setting("ECOSTEAM_PARTNER_ID")
        private_key = setting("ECOSTEAM_PRIVATE_KEY")
        private_key_file = setting("ECOSTEAM_PRIVATE_KEY_FILE")
        if not private_key and private_key_file:
            key_path = Path(private_key_file)
            if not key_path.is_absolute():
                key_path = Path(env_file).resolve().parent / key_path
            try:
                private_key = key_path.read_text(encoding="utf-8")
            except OSError as exc:
                raise ValueError(
                    f"Could not read ECOSTEAM_PRIVATE_KEY_FILE: {key_path}"
                ) from exc
        missing = [
            name
            for name, value in (
                ("ECOSTEAM_PARTNER_ID", partner_id),
                ("ECOSTEAM_PRIVATE_KEY or ECOSTEAM_PRIVATE_KEY_FILE", private_key),
            )
            if not value
        ]
        if missing:
            raise ValueError(f"Missing ECOSteam configuration: {', '.join(missing)}")

        return cls(
            partner_id=partner_id or "",
            private_key=private_key or "",
            base_url=setting("ECOSTEAM_BASE_URL", cls.DEFAULT_BASE_URL)
            or cls.DEFAULT_BASE_URL,
        )

    def get_wallet_balance(self) -> WalletBalance:
        """Fetch the merchant wallet balances from ECOSteam."""
        result = self._post(self.WALLET_BALANCE_PATH)
        data = result.get("ResultData")
        if not isinstance(data, Mapping):
            raise ECOSteamAPIError("ECOSteam response did not contain wallet data")

        return WalletBalance(
            username=_optional_string(data.get("UserName")),
            money=_decimal(data.get("Money")),
            locked_money=_decimal(data.get("LockMoney")),
            purchase_money=_decimal(data.get("PurchaseMoney")),
            purchase_frozen_money=_decimal(data.get("PurchaseFrozenMoney")),
            pending_settlement_money=_decimal(data.get("WaitSettlementMoney")),
        )

    def list_bound_steam_accounts(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
        steam_id: Optional[str] = None,
        trade_link: Optional[str] = None,
        account_status: Optional[int] = None,
        is_hidden: Optional[bool] = None,
        group_name: Optional[str] = None,
    ) -> PagedResult:
        """List bound Steam accounts, optionally filtered by account fields."""
        if not 1 <= page_index <= 9_999_999:
            raise ValueError("page_index must be between 1 and 9999999")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        if account_status is not None and account_status not in (0, 1, 2, 3):
            raise ValueError("account_status must be 0, 1, 2, or 3")
        if group_name is not None and len(group_name) > 50:
            raise ValueError("group_name must not exceed 50 characters")

        params = _without_none(
            {
                "PageIndex": page_index,
                "PageSize": page_size,
                "SteamID": steam_id,
                "TradeLink": trade_link,
                "AccountStatus": account_status,
                "IsHide": is_hidden,
                "GroupName": group_name,
            }
        )
        result = self._post(self.BOUND_STEAM_ACCOUNTS_PATH, params)
        data = _page_data(result)
        accounts = [
            BoundSteamAccount(
                steam_id=str(account.get("SteamId", "")),
                trade_link=str(account.get("TradeLink", "")),
                nickname=_optional_string(account.get("NickName")),
                account_status=_optional_int(account.get("AccountStatus")),
                is_hidden=_optional_bool(account.get("IsHide")),
                group_name=_optional_string(account.get("GroupName")),
                inventory_status=_optional_string(account.get("InventoryStatus")),
            )
            for account in data["PageResult"]
            if isinstance(account, Mapping)
        ]
        return PagedResult(
            page_index=int(data.get("PageIndex") or page_index),
            page_size=int(data.get("PageSize") or page_size),
            total_record=int(data.get("TotalRecord") or 0),
            items=accounts,
        )

    def query_steam_inventory(
        self,
        steam_account: Union[str, BoundSteamAccount],
        *,
        page_index: int = 1,
        page_size: int = 100,
        game_id: str = "730",
        stock_status: Optional[int] = None,
    ) -> PagedResult:
        """Query ECOSteam's tracked inventory for a bound Steam account."""
        steam_id = (
            steam_account.steam_id
            if isinstance(steam_account, BoundSteamAccount)
            else steam_account
        )
        if not steam_id.strip():
            raise ValueError("steam_id must not be empty")
        if not 1 <= page_index <= 9_999_999:
            raise ValueError("page_index must be between 1 and 9999999")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        if stock_status is not None and stock_status not in (-1, 1, 2, 3, 4, 5):
            raise ValueError("stock_status must be -1 or one of 1, 2, 3, 4, 5")

        params = _without_none(
            {
                "PageIndex": page_index,
                "PageSize": page_size,
                "SteamId": steam_id,
                "GameId": game_id,
                "StockStatus": stock_status,
            }
        )
        data = _page_data(self._post(self.STEAM_INVENTORY_PATH, params))
        inventory = [
            dict(item)
            for item in data["PageResult"]
            if isinstance(item, Mapping)
        ]
        return PagedResult(
            page_index=int(data.get("PageIndex") or page_index),
            page_size=int(data.get("PageSize") or page_size),
            total_record=int(data.get("TotalRecord") or 0),
            items=inventory,
        )

    def publish_stock(
        self,
        price: Union[str, Decimal, float],
        *,
        stock_id: Optional[str] = None,
        asset_id: Optional[str] = None,
        game_id: str = "730",
        description: Optional[str] = None,
        is_secret: bool = False,
    ) -> Dict[str, Any]:
        """Publish one inventory item on ECO, using StockId or AssetId.

        API docs: https://docx.ecosteam.cn/api-220956671
        Price is CNY. A successful request can contain a failed item, so both
        the request status and the item's IsSuccess are checked. No retry is
        performed: an ambiguous network failure must be checked before retrying.
        """
        stock_id = stock_id.strip() if stock_id else None
        asset_id = asset_id.strip() if asset_id else None
        if bool(stock_id) == bool(asset_id):
            raise ValueError("provide exactly one of stock_id or asset_id")
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        amount = Decimal(str(price))
        if not amount.is_finite() or amount <= 0:
            raise ValueError("price must be a finite positive amount in CNY")
        if amount != amount.quantize(Decimal("0.01")):
            raise ValueError("price must have at most two decimal places")

        asset = _without_none({
            "StockId": stock_id,
            "AssetId": asset_id,
            "SteamGameId": game_id,
            "Price": float(amount),
            "Description": description,
        })
        data = self._post(self.PUBLISH_STOCK_PATH, {
            "IsSecret": is_secret,
            "Assets": [asset],
        }).get("ResultData")
        if not isinstance(data, list) or len(data) != 1 or not isinstance(data[0], Mapping):
            raise ECOSteamAPIError("ECOSteam returned an unexpected publish result")
        result = dict(data[0])
        if result.get("IsSuccess") is not True:
            message = str(result.get("ErrorMsg") or "ECOSteam could not publish the item")
            raise ECOSteamAPIError(
                f"{message}; publish result: "
                f"{json.dumps(result, ensure_ascii=False, default=str)}"
            )
        return result

    def list_my_sell_goods(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
        game_id: str = "730",
        steam_id: Optional[str] = None,
        is_secret: bool = False,
    ) -> PagedResult:
        """List the authenticated merchant's own listed inventory.

        API docs: https://docx.ecosteam.cn/api-220956674
        Defaults to public listings; is_secret=True queries private listings.
        Items preserves merged listing details, including per-asset GoodsNum,
        Price and AssetId. Prices retain the client's Decimal parsing.
        """
        if not 1 <= page_index <= 9_999_999:
            raise ValueError("page_index must be between 1 and 9999999")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        if steam_id is not None and not steam_id.strip():
            raise ValueError("steam_id must not be empty")
        if not isinstance(is_secret, bool):
            raise ValueError("is_secret must be a boolean")

        params = _without_none({
            "PageIndex": page_index,
            "PageSize": page_size,
            "GameId": game_id,
            "SteamId": steam_id,
            "IsSecret": is_secret,
        })
        data = _page_data(self._post(self.MY_SELL_GOODS_PATH, params))
        return PagedResult(
            page_index=int(data.get("PageIndex") or page_index),
            page_size=int(data.get("PageSize") or page_size),
            total_record=int(data.get("TotalRecord") or 0),
            items=[dict(item) for item in data["PageResult"] if isinstance(item, Mapping)],
        )

    def batch_edit_published_prices(
        self,
        edits: List[Mapping[str, Any]],
        *,
        game_id: str = "730",
    ) -> bool:
        """Change the selling prices of up to 100 published items.

        Each edit is a mapping with `price` (CNY, at most two decimals) and
        exactly one of `asset_id` or `goods_num`.
        API docs: https://docx.ecosteam.cn/api-220956672
        Returns True only when ECO reports ResultData=true.
        """
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        if len(edits) > 100:
            raise ValueError("at most 100 edits per request")

        items: List[Dict[str, Any]] = []
        for edit in edits:
            if not isinstance(edit, Mapping):
                raise ValueError("each edit must be a mapping")
            asset_id = str(edit.get("asset_id") or "").strip()
            goods_num = str(edit.get("goods_num") or "").strip()
            if bool(asset_id) == bool(goods_num):
                raise ValueError("provide exactly one of asset_id or goods_num")
            if "price" not in edit:
                raise ValueError("each edit must contain price")
            try:
                price = Decimal(str(edit["price"]))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(
                    "price must be a finite positive amount in CNY"
                ) from exc
            if not price.is_finite() or price <= 0:
                raise ValueError("price must be a finite positive amount in CNY")
            if price != price.quantize(Decimal("0.01")):
                raise ValueError("price must have at most two decimal places")

            item: Dict[str, Any] = {
                "SellingPrice": float(price),
                "SteamGameId": game_id,
            }
            if asset_id:
                item["AssetId"] = asset_id
            else:
                item["GoodsNum"] = goods_num
            items.append(item)

        if not items:
            return True
        data = self._post(
            self.GOODS_PUBLISHED_BATCH_EDIT_PATH,
            {"goodsBatchEditList": items},
        ).get("ResultData")
        if data is not True:
            raise ECOSteamAPIError(
                f"ECOSteam did not accept the price edit; result: {data!r}"
            )
        return True

    def offshelf_goods(
        self,
        assets: List[Mapping[str, Any]],
        *,
        game_id: str = "730",
    ) -> List[Dict[str, Any]]:
        """Take up to 100 listed/pre-sale items off the market.

        API docs: https://docx.ecosteam.cn/api-220956673
        Each entry is a mapping with exactly one of `goods_num` or `asset_id`.
        Returns one result per requested item, including GoodsNum, AssetId,
        IsSuccess and ErrorMsg.
        """
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        if len(assets) > 100:
            raise ValueError("at most 100 items per request")

        items: List[Dict[str, Any]] = []
        for asset in assets:
            if not isinstance(asset, Mapping):
                raise ValueError("each asset must be a mapping")
            goods_num = str(asset.get("goods_num") or "").strip()
            asset_id = str(asset.get("asset_id") or "").strip()
            if bool(goods_num) == bool(asset_id):
                raise ValueError("provide exactly one of goods_num or asset_id")
            item: Dict[str, Any] = {"SteamGameId": game_id}
            if goods_num:
                item["GoodsNum"] = goods_num
            else:
                item["AssetId"] = asset_id
            items.append(item)

        if not items:
            return []
        data = self._post(
            self.OFFSHELF_GOODS_PATH, {"goodsNumList": items}
        ).get("ResultData")
        if not isinstance(data, list) or any(not isinstance(item, Mapping) for item in data):
            raise ECOSteamAPIError("ECOSteam returned an unexpected offshelf result")
        return [dict(item) for item in data]

    def list_sell_goods(
        self,
        hash_name: str,
        *,
        start_wear: Union[str, Decimal, float] = "0",
        end_wear: Union[str, Decimal, float] = "1",
        page_index: int = 1,
        page_size: int = 100,
    ) -> PagedResult:
        """List CS2 items currently for sale, filtered by wear (excludes presales).

        API docs: https://s.apifox.cn/8dd30eef-e628-4390-b503-846412c608ee/api-220956650
        The API does not document ordering or whether wear endpoints are inclusive.
        """
        start, end = Decimal(str(start_wear)), Decimal(str(end_wear))
        if not hash_name.strip():
            raise ValueError("hash_name must not be empty")
        if not start.is_finite() or not end.is_finite() or not 0 <= start < end <= 1:
            raise ValueError("wear range must satisfy 0 <= start_wear < end_wear <= 1")
        if not 1 <= page_index <= 9_999_999 or not 1 <= page_size <= 100:
            raise ValueError("invalid page_index or page_size")
        data = _page_data(self._post(self.SELL_GOODS_PATH, {
            "GameId": "730",
            "HashName": hash_name,
            "GoodRange": 1,
            "StartPaintWear": float(start),
            "EndPaintWear": float(end),
            "PageIndex": page_index,
            "PageSize": page_size,
        }))
        return PagedResult(
            page_index=int(data.get("PageIndex") or page_index),
            page_size=int(data.get("PageSize") or page_size),
            total_record=int(data.get("TotalRecord") or 0),
            items=[dict(item) for item in data["PageResult"] if isinstance(item, Mapping)],
        )

    def list_purchase_goods(
        self,
        hash_name: str,
        *,
        game_id: str = "730",
        wear_min: Optional[Union[str, Decimal, float]] = None,
        wear_max: Optional[Union[str, Decimal, float]] = None,
        paint_index_label: Optional[str] = None,
        fade_min: Optional[Union[str, Decimal, float]] = None,
        fade_max: Optional[Union[str, Decimal, float]] = None,
        tier_label: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch up to 20 matching market buy orders (no pagination).

        API docs: https://docx.ecosteam.cn/api-509933945
        UnitPrice is the buy price; CurCount is the current requested quantity.
        Returned WearMin/WearMax=-1 means unrestricted wear. Optional filters
        are omitted unless supplied; prices retain the client's Decimal parsing.
        """
        if not hash_name.strip():
            raise ValueError("hash_name must not be empty")
        if not game_id.strip():
            raise ValueError("game_id must not be empty")

        params = _without_none({
            "GameId": game_id,
            "HashName": hash_name,
            "PaintIndexLabel": paint_index_label,
            "TierLabel": tier_label,
        })
        for name, lower, upper, minimum in (
            ("Wear", wear_min, wear_max, Decimal("0")),
            ("Fade", fade_min, fade_max, Decimal("0.8")),
        ):
            start = Decimal(str(lower)) if lower is not None else None
            end = Decimal(str(upper)) if upper is not None else None
            for suffix, value in (("Min", start), ("Max", end)):
                if value is not None:
                    if not value.is_finite() or not minimum <= value <= 1:
                        raise ValueError(f"{name}{suffix} must be between {minimum} and 1")
                    params[f"{name}{suffix}"] = float(value)
            if start is not None and end is not None and start > end:
                raise ValueError(f"{name}Min must not exceed {name}Max")

        data = self._post(self.PURCHASE_GOODS_PATH, params).get("ResultData")
        if data is None:
            return []
        if not isinstance(data, list) or any(not isinstance(item, Mapping) for item in data):
            raise ECOSteamAPIError("ECOSteam response did not contain a purchase list")
        return [dict(item) for item in data]

    def publish_purchase(
        self,
        hash_name: str,
        unit_price: Union[str, Decimal, float],
        count: int,
        *,
        game_id: str = "730",
        steam_id: Optional[str] = None,
        trade_link: Optional[str] = None,
        is_support_presale: bool = False,
        wear_min: Optional[Union[str, Decimal, float]] = None,
        wear_max: Optional[Union[str, Decimal, float]] = None,
        style: Optional[int] = None,
        fade_min: Optional[Union[str, Decimal, float]] = None,
        fade_max: Optional[Union[str, Decimal, float]] = None,
    ) -> Dict[str, Any]:
        """Publish a buy order on ECO and return its PurchaseId.

        API docs: https://docx.ecosteam.cn/api-220956676
        unit_price is CNY per item. Supply the receiving SteamId or TradeLink;
        SteamId takes precedence when both are provided. Unsupported item
        attributes should be omitted. No automatic retry is performed.
        """
        if not hash_name.strip() or not game_id.strip():
            raise ValueError("hash_name and game_id must not be empty")
        steam_id = steam_id.strip() if steam_id else None
        trade_link = trade_link.strip() if trade_link else None
        if not steam_id and not trade_link:
            raise ValueError("provide steam_id or trade_link for receiving items")
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 9_999_999:
            raise ValueError("count must be an integer between 1 and 9999999")
        price = Decimal(str(unit_price))
        if not price.is_finite() or not Decimal("0.01") <= price <= 9_999_999:
            raise ValueError("unit_price must be between 0.01 and 9999999 CNY")
        if price != price.quantize(Decimal("0.01")):
            raise ValueError("unit_price must have at most two decimal places")
        if not isinstance(is_support_presale, bool):
            raise ValueError("is_support_presale must be a boolean")
        if style is not None and (type(style) is not int or not 0 <= style <= 8):
            raise ValueError("style must be an integer between 0 and 8")

        params = _without_none({
            "GameId": game_id,
            "HashName": hash_name,
            "UnitPrice": float(price),
            "Count": count,
            "SteamId": steam_id,
            "TradeLink": trade_link,
            "IsSupportPreSale": is_support_presale,
            "Style": style,
        })
        for name, lower, upper, precision in (
            ("Wear", wear_min, wear_max, Decimal("0.01")),
            ("Fade", fade_min, fade_max, Decimal("0.001")),
        ):
            start = Decimal(str(lower)) if lower is not None else None
            end = Decimal(str(upper)) if upper is not None else None
            for suffix, value in (("Min", start), ("Max", end)):
                if value is not None:
                    if not value.is_finite() or not 0 <= value <= 1:
                        raise ValueError(f"{name}{suffix} must be between 0 and 1")
                    if value != value.quantize(precision):
                        raise ValueError(f"{name}{suffix} must use precision {precision}")
                    params[f"{name}{suffix}"] = float(value)
            if start is not None and end is not None and start > end:
                raise ValueError(f"{name}Min must not exceed {name}Max")

        data = self._post(self.PUBLISH_PURCHASE_PATH, params).get("ResultData")
        if not isinstance(data, Mapping) or not data.get("PurchaseId"):
            raise ECOSteamAPIError("ECOSteam did not return a PurchaseId; check my buy orders before retrying")
        return dict(data)

    def supply_purchase_sale(
        self,
        hash_name: str,
        stock_ids: List[str],
        sell_price: Union[str, Decimal, float],
        *,
        game_id: str = "730",
        is_presale: bool = False,
    ) -> List[str]:
        """Supply stock items to existing market buy orders (CNY).

        API docs: https://docx.ecosteam.cn/api-288864432
        Up to 100 StockIds per request; SellPrice is the minimum acceptable
        price per item. is_presale also supplies cooldown inventory and
        charges a deposit of 10% of the supplied price. Returns the created
        OrderIds (plus PreSaleOrderIds) and raises when ECO creates none.
        """
        if not hash_name.strip() or not game_id.strip():
            raise ValueError("hash_name and game_id must not be empty")
        if not 1 <= len(stock_ids) <= 100:
            raise ValueError("stock_ids must hold 1-100 items")
        ids = [str(stock_id).strip() for stock_id in stock_ids]
        if any(not stock_id for stock_id in ids) or len(set(ids)) != len(ids):
            raise ValueError("stock_ids must not be empty or duplicated")
        price = Decimal(str(sell_price))
        if not price.is_finite() or not Decimal("0.01") <= price <= 9_999_999:
            raise ValueError("sell_price must be 0.01-9999999 CNY")
        if price != price.quantize(Decimal("0.01")):
            raise ValueError("sell_price must have at most two decimal places")
        if not isinstance(is_presale, bool):
            raise ValueError("is_presale must be a boolean")

        data = self._post(self.PURCHASE_SALE_SUPPLY_PATH, {
            "StockIdList": ids,
            "GameId": game_id,
            "SellPrice": float(price),
            "HashName": hash_name,
            "IsPresale": is_presale,
        }).get("ResultData")
        if not isinstance(data, Mapping):
            raise ECOSteamAPIError("ECOSteam returned an unexpected supply result")
        order_ids = [
            str(value) for value in (data.get("OrderIds") or [])
            if str(value).strip()
        ]
        presale_ids = [
            str(value) for value in (data.get("PreSaleOrderIds") or [])
            if str(value).strip()
        ]
        if not order_ids and not presale_ids:
            raise ECOSteamAPIError("ECOSteam did not create any supply order")
        return order_ids + presale_ids

    def list_my_purchase_goods(
        self,
        *,
        page_index: int = 1,
        page_size: int = 100,
        game_id: str = "730",
        hash_name: Optional[str] = None,
        purchase_id: Optional[str] = None,
        state: Optional[int] = None,
        steam_id: Optional[str] = None,
        trade_link: Optional[str] = None,
    ) -> PagedResult:
        """List the authenticated merchant's published buy orders.

        API docs: https://docx.ecosteam.cn/api-220956679
        state filters: 0=paused, 1=buying; None omits the filter.
        Returned State may also be 2 (offline). Items preserve all API fields,
        including PurchaseId, UnitPrice, CurCount and CurMaxPrice.
        """
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        if not 1 <= page_index <= 9_999_999:
            raise ValueError("page_index must be between 1 and 9999999")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        if state is not None and state not in (0, 1):
            raise ValueError("state must be 0 (paused) or 1 (buying)")

        params = _without_none({
            "GameId": game_id,
            "HashName": hash_name,
            "PurchaseId": purchase_id,
            "PageIndex": page_index,
            "PageSize": page_size,
            "State": state,
            "SteamId": steam_id,
            "TradeLink": trade_link,
        })
        data = _page_data(self._post(self.MY_PURCHASE_GOODS_PATH, params))
        return PagedResult(
            page_index=int(data.get("PageIndex") or page_index),
            page_size=int(data.get("PageSize") or page_size),
            total_record=int(data.get("TotalRecord") or 0),
            items=[dict(item) for item in data["PageResult"] if isinstance(item, Mapping)],
        )

    def list_buyer_orders(
        self, start_time: datetime, end_time: datetime, *, page_index: int = 1, page_size: int = 100,
        game_id: str = "730", order_state: Optional[int] = None,
    ) -> PagedResult:
        """List this merchant's buy orders created in [start_time, end_time].

        API docs: https://docx.ecosteam.cn/api-220956664
        The span may not exceed 31 days. order_state: 6=success, 3=cancelled,
        30=trade protection, etc. Items lack the asset id; use
        get_buyer_order_detail for it.
        """
        return self._order_page(self.BUYER_ORDERS_PATH, start_time, end_time, page_index, page_size, game_id, order_state)

    def get_buyer_order_detail(self, order_num: str, *, game_id: str = "730") -> Dict[str, Any]:
        """Return one buy order's item, including AssetId, NewAssetId and BuyerSteamID.

        API docs: https://docx.ecosteam.cn/api-220956661
        AssetId is the seller's id; NewAssetId, when present, is the id the
        item received in the buyer's inventory.
        """
        return self._order_detail(self.BUYER_ORDER_DETAIL_PATH, order_num, game_id)

    def list_seller_orders(
        self, start_time: datetime, end_time: datetime, *, page_index: int = 1, page_size: int = 100,
        game_id: str = "730", order_state: Optional[int] = None,
    ) -> PagedResult:
        """List this merchant's sell orders created in [start_time, end_time].

        API docs: https://docx.ecosteam.cn/api-220956665
        The span may not exceed 31 days. Items include SteamId and AssetId of
        the sold item in the seller's inventory.
        """
        return self._order_page(self.SELLER_ORDERS_PATH, start_time, end_time, page_index, page_size, game_id, order_state)

    def get_seller_order_detail(self, order_num: str, *, game_id: str = "730") -> Dict[str, Any]:
        """Return one sell order, including TotalMoney and SellerFee.

        API docs: https://docx.ecosteam.cn/api-220956668
        """
        return self._order_detail(self.SELLER_ORDER_DETAIL_PATH, order_num, game_id)

    def buy_by_hash_name(
        self, hash_name: str, max_price: Union[str, Decimal], max_count: int, trade_link: str, merchant_no: str,
        *, game_id: str = "730",
    ) -> Dict[str, Any]:
        """Buy up to max_count listings of hash_name priced at most max_price (CNY).

        API docs: https://docx.ecosteam.cn/api-220956656
        Pays from the main wallet. merchant_no makes the request idempotent on
        ECO's side; after any failure, look the orders up with
        query_order_status(merchant_nos=[merchant_no]) before retrying. A
        successful call may return no purchase details, so the orders are the
        record of what was bought.
        """
        price = Decimal(str(max_price))
        if not hash_name.strip() or not trade_link.strip() or not game_id.strip():
            raise ValueError("hash_name, trade_link and game_id must not be empty")
        if not price.is_finite() or not Decimal("0.01") <= price <= 9_999_999 or price != price.quantize(Decimal("0.01")):
            raise ValueError("max_price must be 0.01-9999999 CNY with at most two decimals")
        if isinstance(max_count, bool) or not isinstance(max_count, int) or not 1 <= max_count <= 9_999_999:
            raise ValueError("max_count must be an integer between 1 and 9999999")
        if not 1 <= len(merchant_no) <= 64:
            raise ValueError("merchant_no must be 1-64 characters")
        data = self._post(self.BUY_BY_HASH_NAME_PATH, {
            "GameId": game_id,
            "HashName": hash_name,
            "Price": float(price),
            "TradeLink": trade_link,
            "MaxCount": max_count,
            "MerchantNo": merchant_no,
        }).get("ResultData")
        return dict(data) if isinstance(data, Mapping) else {}

    def get_market_prices(self, hash_names: List[str], *, game_id: str = "730") -> Dict[str, Dict[str, Any]]:
        """Return ECO market prices by hash name (at most 100 names).

        API docs: https://docx.ecosteam.cn/api-220956651
        Each entry has MinPrice (lowest listing), QGMaxPrice (highest buy
        order), SellCount and QGTotal; names with no data are absent.
        """
        if not hash_names or len(hash_names) > 100 or any(not name.strip() for name in hash_names):
            raise ValueError("hash_names must hold 1-100 non-empty names")
        data = self._post(self.BATCH_SELLING_PRICE_PATH, {"GameID": game_id, "HashName": list(hash_names)}).get("ResultData")
        if data is None:
            return {}
        if not isinstance(data, list) or any(not isinstance(item, Mapping) for item in data):
            raise ECOSteamAPIError("ECOSteam response did not contain a price list")
        return {str(item.get("HashName")): dict(item) for item in data}

    def query_order_status(
        self, *, merchant_nos: Optional[List[str]] = None, order_nums: Optional[List[str]] = None, game_id: str = "730",
    ) -> List[Dict[str, Any]]:
        """Return buy orders by merchant numbers or order numbers (at most 100 each).

        API docs: https://docx.ecosteam.cn/api-220956659
        OrderStateCode: 7 unpaid, 1/8/2 delivering, 9 on hold, 30 trade
        protection, 6 success, 3 cancelled.
        """
        merchant_nos, order_nums = list(merchant_nos or []), list(order_nums or [])
        if not merchant_nos and not order_nums:
            raise ValueError("provide merchant_nos or order_nums")
        if len(merchant_nos) > 100 or len(order_nums) > 100:
            raise ValueError("at most 100 merchant_nos and 100 order_nums per request")
        data = self._post(self.ORDER_STATUS_PATH, _without_none({
            "MerchantNos": merchant_nos or None,
            "OrderNums": order_nums or None,
            "GameId": game_id,
        })).get("ResultData")
        if data is None:
            return []
        if not isinstance(data, list) or any(not isinstance(item, Mapping) for item in data):
            raise ECOSteamAPIError("ECOSteam response did not contain an order status list")
        return [dict(item) for item in data]

    def edit_purchase(self, purchase: Mapping[str, Any], count: int) -> None:
        """Set a buy order's requested count, keeping its other settings.

        API docs: https://docx.ecosteam.cn/api-220956677
        After an edit ECO counts from the new Count without subtracting what
        the order already received, so pass the remaining count (CurCount,
        i.e. total minus received) plus or minus the change.
        purchase is the order as returned by list_my_purchase_goods; its price,
        wear range, style and presale flag are sent back unchanged. ECO requires
        count >= 1; use stop_purchase to end the order instead.
        """
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 9_999_999:
            raise ValueError("count must be an integer between 1 and 9999999")
        params = _without_none({
            "PurchaseId": purchase["PurchaseId"],
            "UnitPrice": float(Decimal(str(purchase["UnitPrice"]))),
            "Count": count,
            "Style": purchase.get("Style"),
            "IsSupportPreSale": purchase.get("IsSupportPreSale"),
        })
        low, high = (Decimal(str(purchase.get(name) if purchase.get(name) is not None else -1)) for name in ("WearMin", "WearMax"))
        # Unrestricted orders read back as 0.0/0.0 (or -1); omitting the fields keeps them unrestricted.
        if low > 0 or 0 < high < 1:
            params["WearMin"], params["WearMax"] = float(max(low, Decimal(0))), float(high if 0 < high <= 1 else Decimal(1))
        self._post(self.EDIT_PURCHASE_PATH, params)

    def stop_purchase(self, purchase_id: str) -> None:
        """End a buy order permanently.

        API docs: https://docx.ecosteam.cn/api-220956678
        """
        if not purchase_id.strip():
            raise ValueError("purchase_id must not be empty")
        self._post(self.STOP_PURCHASE_PATH, {"PurchaseId": purchase_id})

    @classmethod
    def order_time(cls, value: str) -> datetime:
        """Parse an ECO order time (China time, 'yyyy-MM-dd HH:mm:ss') as aware UTC."""
        return datetime.strptime(value, "%Y-%m-%d %H:%M:%S").replace(tzinfo=cls.ORDER_TIMEZONE).astimezone(timezone.utc)

    def _order_page(
        self, path: str, start_time: datetime, end_time: datetime, page_index: int, page_size: int,
        game_id: str, order_state: Optional[int],
    ) -> PagedResult:
        if start_time.tzinfo is None or end_time.tzinfo is None:
            raise ValueError("start_time and end_time must be timezone-aware")
        if not start_time <= end_time <= start_time + self.MAX_ORDER_QUERY_SPAN:
            raise ValueError("end_time must be after start_time and within 31 days of it")
        if not game_id.strip():
            raise ValueError("game_id must not be empty")
        if not 1 <= page_index <= 9_999_999:
            raise ValueError("page_index must be between 1 and 9999999")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100")
        params = _without_none({
            "StartTime": f"{start_time.astimezone(self.ORDER_TIMEZONE):%Y-%m-%d %H:%M:%S}",
            "EndTime": f"{end_time.astimezone(self.ORDER_TIMEZONE):%Y-%m-%d %H:%M:%S}",
            "PageIndex": page_index,
            "PageSize": page_size,
            "GameId": game_id,
            "OrderState": order_state,
        })
        data = _page_data(self._post(path, params))
        return PagedResult(
            page_index=int(data.get("PageIndex") or page_index),
            page_size=int(data.get("PageSize") or page_size),
            total_record=int(data.get("TotalRecord") or 0),
            items=[dict(item) for item in data["PageResult"] if isinstance(item, Mapping)],
        )

    def _order_detail(self, path: str, order_num: str, game_id: str) -> Dict[str, Any]:
        if not order_num.strip() or not game_id.strip():
            raise ValueError("order_num and game_id must not be empty")
        data = self._post(path, {"OrderNum": order_num, "GameId": game_id}).get("ResultData")
        if not isinstance(data, Mapping) or str(data.get("OrderNum")) != order_num:
            raise ECOSteamAPIError("ECOSteam did not return the requested order")
        return dict(data)

    def get_wear_floor_price(
        self,
        hash_name: str,
        start_wear: Union[str, Decimal, float],
        end_wear: Union[str, Decimal, float],
    ) -> WearFloorPrice:
        """Scan every page for the lowest listing in [start, end), including 1.0.

        Returns price=None when no listing exists. Prices are listing prices,
        not Steam reference prices. Pagination is a live scan, not a snapshot.
        """
        start, end = Decimal(str(start_wear)), Decimal(str(end_wear))
        cheapest = None
        count = 0
        page_index = 1
        while True:
            page = self.list_sell_goods(
                hash_name, start_wear=start, end_wear=end, page_index=page_index,
            )
            if not page.items and (page_index - 1) * page.page_size < page.total_record:
                raise ECOSteamAPIError("ECOSteam returned an incomplete listing page")
            for item in page.items:
                wear = Decimal(str(item["PaintWear"]))
                price = Decimal(str(item["SellingPrice"]))
                if not wear.is_finite() or not price.is_finite() or price <= 0:
                    raise ECOSteamAPIError("ECOSteam returned invalid listing wear or price")
                if item.get("HashName") != hash_name:
                    raise ECOSteamAPIError("ECOSteam returned a different market item")
                if start <= wear and (wear < end or wear == end == 1):
                    count += 1
                    if cheapest is None or price < cheapest[0]:
                        cheapest = (price, item.get("GoodsNum"), wear)
            if page_index * page.page_size >= page.total_record:
                break
            page_index += 1
            time.sleep(1)
        return WearFloorPrice(
            hash_name=hash_name, start_wear=start, end_wear=end,
            price=cheapest[0] if cheapest else None,
            goods_num=_optional_string(cheapest[1]) if cheapest else None,
            paint_wear=cheapest[2] if cheapest else None,
            listing_count=count,
        )

    def get_configured_wear_floor_prices(
        self,
        hash_name: str,
        wear_category: str,
        *,
        wear_file: Union[str, Path] = Path(__file__).resolve().parents[1] / "config/wear.json",
    ) -> List[WearFloorPrice]:
        """Query adjacent intervals from the manually maintained wear.json.

        hash_name must include the matching exterior, e.g. (Field-Tested) for
        wear_category='field_tested'. StatTrak and normal items remain separate.
        """
        exteriors = {
            "factory_new": "Factory New", "minimal_wear": "Minimal Wear",
            "field_tested": "Field-Tested", "well_worn": "Well-Worn",
            "battle_scarred": "Battle-Scarred",
        }
        if wear_category not in exteriors or not hash_name.endswith(f"({exteriors[wear_category]})"):
            raise ValueError("wear_category must match the hash_name exterior")
        config = json.loads(Path(wear_file).read_text(encoding="utf-8"))
        bounds = [Decimal(str(value)) for value in config[wear_category]]
        if len(bounds) < 2 or any(not value.is_finite() for value in bounds) or not (
            0 <= bounds[0] < bounds[-1] <= 1
        ) or any(a >= b for a, b in zip(bounds, bounds[1:])):
            raise ValueError("wear boundaries must be strictly increasing within [0, 1]")
        prices = []
        for start, end in zip(bounds, bounds[1:]):
            if prices:
                time.sleep(1)
            prices.append(self.get_wear_floor_price(hash_name, start, end))
        return prices

    def _post(self, path: str, params: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        payload: Dict[str, Any] = dict(params or {})
        payload.update(
            {
                "PartnerId": self.partner_id,
                "Timestamp": str(int(time.time())),
            }
        )
        payload["Sign"] = self.sign(payload)

        request = Request(
            f"{self.base_url}/{path.lstrip('/')}",
            data=json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
            headers={
                "Content-Type": "application/json-patch+json",
                "Accept-Encoding": "gzip, deflate",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = _decode_http_body(
                    response.read(), response.headers.get("Content-Encoding", "")
                )
        except HTTPError as exc:
            body = _decode_http_body(
                exc.read(), exc.headers.get("Content-Encoding", ""), errors="replace"
            )
            raise ECOSteamAPIError(
                f"ECOSteam HTTP {exc.code}: {body or exc.reason}"
            ) from exc
        except URLError as exc:
            raise ECOSteamAPIError(f"Could not reach ECOSteam: {exc.reason}") from exc

        try:
            result = json.loads(body, parse_float=Decimal)
        except (json.JSONDecodeError, TypeError) as exc:
            raise ECOSteamAPIError("ECOSteam returned invalid JSON") from exc
        if not isinstance(result, dict):
            raise ECOSteamAPIError("ECOSteam returned an unexpected response")

        result_code = str(result.get("ResultCode", ""))
        if result_code != "0":
            raise ECOSteamAPIError(
                str(result.get("ResultMsg") or "ECOSteam request failed"),
                result_code=result_code or None,
            )
        return result

    def sign(self, params: Mapping[str, Any]) -> str:
        """Sign top-level request parameters using SHA256withRSA."""
        unsigned = {key: value for key, value in params.items() if key != "Sign" and value is not None}
        message = "&".join(
            f"{key}={_signature_value(unsigned[key])}"
            for key in sorted(unsigned, key=_ecosteam_sort_key)
        )
        signature = self._private_key.sign(
            message.encode("utf-8"),
            padding.PKCS1v15(),
            hashes.SHA256(),
        )
        return base64.b64encode(signature).decode("ascii")

    @staticmethod
    def _load_private_key(private_key: str) -> Any:
        normalized = private_key.strip().replace("\\n", "\n")
        candidates = [normalized]
        if "-----BEGIN" not in normalized:
            body = "".join(normalized.split())
            candidates = [
                f"-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----",
                f"-----BEGIN RSA PRIVATE KEY-----\n{body}\n-----END RSA PRIVATE KEY-----",
            ]

        for candidate in candidates:
            try:
                return serialization.load_pem_private_key(candidate.encode(), password=None)
            except (TypeError, ValueError):
                continue
        raise ValueError("ECOSTEAM_PRIVATE_KEY is not a valid unencrypted RSA private key")


def _read_dotenv(path: Path) -> Dict[str, str]:
    if not path.is_file():
        return {}

    values: Dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, value = line.split("=", 1)
        name, value = name.strip(), value.strip()
        if value[:1] == value[-1:] and value[:1] in {'"', "'"}:
            value = value[1:-1]
        values[name] = value
    return values


def _ecosteam_sort_key(name: str) -> tuple:
    def rank(character: str) -> tuple:
        if character.isdigit():
            return 0, ord(character)
        if "a" <= character <= "z":
            return 1, ord(character)
        if "A" <= character <= "Z":
            return 2, ord(character)
        return 3, ord(character)

    return tuple(rank(character) for character in name)


def _signature_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, bool):
        # ECO signs top-level booleans as True/False; nested JSON remains lowercase.
        return "True" if value else "False"
    return str(value)


def _decimal(value: Any) -> Decimal:
    return Decimal(str(0 if value is None else value))


def _optional_string(value: Any) -> Optional[str]:
    return None if value is None else str(value)


def _optional_int(value: Any) -> Optional[int]:
    return None if value is None else int(value)


def _optional_bool(value: Any) -> Optional[bool]:
    return None if value is None else bool(value)


def _without_none(values: Mapping[str, Any]) -> Dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def _page_data(result: Mapping[str, Any]) -> Dict[str, Any]:
    data = result.get("ResultData")
    if not isinstance(data, Mapping):
        raise ECOSteamAPIError("ECOSteam response did not contain page data")
    page_result = data.get("PageResult")
    return {
        "PageIndex": data.get("PageIndex"),
        "PageSize": data.get("PageSize"),
        "TotalRecord": data.get("TotalRecord"),
        "PageResult": page_result if isinstance(page_result, list) else [],
    }


def _decode_http_body(
    body: bytes, content_encoding: str, *, errors: str = "strict"
) -> str:
    encoding = content_encoding.lower()
    if encoding == "gzip" or body.startswith(b"\x1f\x8b"):
        body = gzip.decompress(body)
    elif encoding == "deflate":
        body = zlib.decompress(body)
    return body.decode("utf-8", errors=errors)
