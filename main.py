from __future__ import annotations

import argparse
import csv
import os
import pdb
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import tkinter as tk
from tkinter import messagebox, ttk
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure
import random
import time
import sys
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
from apply_equity_curve_win_loss_counter import calculate_consecutive_losses_today, determine_trade_decision

try:
    import pywinauto
    from pywinauto.keyboard import send_keys
    PYWINAUTO_AVAILABLE = True
except ImportError:
    PYWINAUTO_AVAILABLE = False

from ibapi.contract import Contract
from ibapi.client import EClient
from ibapi.common import BarData
from ibapi.order import Order
from ibapi.wrapper import EWrapper

try:
    import MetaTrader5 as mt5
except ImportError:
    mt5 = None


@dataclass(frozen=True)
class IBConfig:
    host: str
    port: int
    client_id: int
    timeout: float
    symbol: str
    exchange: str
    currency: str
    sec_type: str
    expiry: str | None
    duration: str
    bar_size: str
    what_to_show: str
    use_rth: int
    keep_up_to_date: bool
    multiplier: str


class IBConnectionApp(EWrapper, EClient):
    def __init__(self) -> None:
        EClient.__init__(self, self)
        self.connected_event = threading.Event()
        self.contract_details_event = threading.Event()
        self.positions_event = threading.Event()
        self._next_valid_order_id: int | None = None
        self._bars: list[tuple[str, float, float, float, float]] = []
        self._positions: dict[str, float] = {}
        self._bracket_orders: dict[str, list[int]] = {}
        self._min_tick: float | None = None
        self._atr_period = 14
        self._last_atr = 0.0
        self._last_close = 0.0
        self._last_high = 0.0
        self._last_low = 0.0
        self._order_lock = threading.Lock()

    def nextValidId(self, orderId: int) -> None:
        self._next_valid_order_id = orderId
        self.connected_event.set()
        print(f"Connected. Next valid order id: {orderId}")

    def historicalData(self, reqId: int, bar: BarData) -> None:
        self._record_bar(reqId, bar, "Historical")

    def historicalDataUpdate(self, reqId: int, bar: BarData) -> None:
        self._record_bar(reqId, bar, "Update")

    def contractDetails(self, reqId, contractDetails) -> None:  # type: ignore[no-untyped-def]
        self._min_tick = float(contractDetails.minTick)
        print(f"Contract min tick for req {reqId}: {self._min_tick}")

    def contractDetailsEnd(self, reqId: int) -> None:
        self.contract_details_event.set()

    def position(self, account, contract, position, avgCost) -> None:  # type: ignore[no-untyped-def]
        self._positions[contract.symbol] = float(position)

    def positionEnd(self) -> None:
        self.positions_event.set()

    def _record_bar(self, reqId: int, bar: BarData, label: str) -> None:
        bar_date = str(bar.date)
        row = (bar_date, float(bar.open), float(bar.high), float(bar.low), float(bar.close))
        if self._bars and self._bars[-1][0] == bar_date:
            self._bars[-1] = row
        else:
            self._bars.append(row)

        atr = self._average_true_range()
        self._last_atr = atr
        self._last_close = row[4]
        self._last_high = row[2]
        self._last_low = row[3]
        # print(
        #     f"{label} {reqId}: {bar.date} O={bar.open} H={bar.high} "
        #     f"L={bar.low} C={bar.close} V={bar.volume} ATR({self._atr_period})={atr:.2f}"
        # )

    def _average_true_range(self) -> float:
        if len(self._bars) < 2:
            return 0.0

        true_ranges: list[float] = []
        previous_close = self._bars[0][4]
        for _, _, high, low, close in self._bars[1:]:
            true_range = max(
                high - low,
                abs(high - previous_close),
                abs(low - previous_close),
            )
            true_ranges.append(true_range)
            previous_close = close

        period = min(self._atr_period, len(true_ranges))
        atr = sum(true_ranges[:period]) / period
        for true_range in true_ranges[period:]:
            atr = ((atr * (self._atr_period - 1)) + true_range) / self._atr_period
        return atr

    def error(
        self,
        reqId: int,
        errorCode: int,
        errorString: str,
        advancedOrderRejectJson: str = "",
    ) -> None:
        print(f"IB error {errorCode} on req {reqId}: {errorString}")
        if errorCode == 200:
            print("Check the expiry month and exchange on the futures contract.")
        # Connection lost errors
        if errorCode in [1100, 1101, 1102, 503, 504]:
            print("IB connection lost or disconnected")
            self.connected_event.clear()

    @property
    def next_valid_order_id(self) -> int | None:
        return self._next_valid_order_id

    @property
    def last_atr(self) -> float:
        return self._last_atr

    @property
    def last_close(self) -> float:
        return self._last_close

    @property
    def last_high(self) -> float:
        return self._last_high

    @property
    def last_low(self) -> float:
        return self._last_low

    @property
    def min_tick(self) -> float | None:
        return self._min_tick

    def request_contract_min_tick(self, req_id: int, contract: Contract, timeout: float) -> float:
        self._min_tick = None
        self.contract_details_event.clear()
        self.reqContractDetails(req_id, contract)
        if not self.contract_details_event.wait(timeout):
            raise TimeoutError("Timed out waiting for contract details")
        if self._min_tick is None or self._min_tick <= 0:
            raise RuntimeError("IB did not return a valid min tick")
        return self._min_tick

    def request_positions(self, timeout: float) -> None:
        self.positions_event.clear()
        self.reqPositions()
        self.positions_event.wait(timeout)

    def current_position(self, symbol: str) -> float:
        return self._positions.get(symbol, 0.0)

    def _register_bracket_orders(self, symbol: str, order_ids: list[int]) -> None:
        self._bracket_orders[symbol] = order_ids

    def _cancel_bracket_orders(self, symbol: str) -> None:
        order_ids = self._bracket_orders.pop(symbol, [])
        for order_id in order_ids:
            print(f"Cancelling bracket order {order_id} for {symbol}")
            self.cancelOrder(order_id)

    @staticmethod
    def _create_base_order(action: str, quantity: int) -> Order:
        """Create base order with common fields."""
        order = Order()
        order.action = action
        order.totalQuantity = quantity
        order.tif = "DAY"
        order.eTradeOnly = ""
        order.firmQuoteOnly = ""
        order.account = "U14659833"
        return order

    @staticmethod
    def _market_order(action: str, quantity: int) -> Order:
        order = IBConnectionApp._create_base_order(action, quantity)
        order.orderType = "MKT"
        return order

    @staticmethod
    def _limit_order(action: str, quantity: int, limit_price: float) -> Order:
        order = IBConnectionApp._create_base_order(action, quantity)
        order.orderType = "LMT"
        order.lmtPrice = limit_price
        return order

    @staticmethod
    def _stop_order(action: str, quantity: int, stop_price: float) -> Order:
        order = IBConnectionApp._create_base_order(action, quantity)
        order.orderType = "STP"
        order.auxPrice = stop_price
        return order

    def place_market_order(self, contract: Contract, action: str, quantity: int) -> int:
        if self._next_valid_order_id is None:
            raise RuntimeError("No valid order id received from IB")
        if quantity <= 0:
            raise ValueError("Quantity must be positive")

        with self._order_lock:
            order_id = self._next_valid_order_id
            self._next_valid_order_id += 1

        order = self._market_order(action, quantity)
        print(f"Placing market order: {action} {quantity} {contract.symbol} (id {order_id})")
        self.placeOrder(order_id, contract, order)
        return order_id

    def place_bracket_market_order(
        self,
        contract: Contract,
        action: str,
        quantity: int,
        take_profit: float,
        stop_loss: float,
    ) -> int:
        if self._next_valid_order_id is None:
            raise RuntimeError("No valid order id received from IB")
        if quantity <= 0:
            raise ValueError("Quantity must be positive")

        with self._order_lock:
            parent_id = self._next_valid_order_id
            self._next_valid_order_id += 3

        parent = self._market_order(action, quantity)
        parent.orderId = parent_id
        parent.transmit = False

        opposite = "SELL" if action == "BUY" else "BUY"
        take_profit_order = self._limit_order(opposite, quantity, take_profit)
        take_profit_order.orderId = parent_id + 1
        take_profit_order.parentId = parent_id
        take_profit_order.transmit = False

        stop_loss_order = self._stop_order(opposite, quantity, stop_loss)
        stop_loss_order.orderId = parent_id + 2
        stop_loss_order.parentId = parent_id
        stop_loss_order.transmit = True

        print(
            f"Placing bracket order: {action} MKT, TP={take_profit:.2f}, "
            f"SL={stop_loss:.2f}, parent id {parent_id}"
        )
        self.placeOrder(parent_id, contract, parent)
        self.placeOrder(parent_id + 1, contract, take_profit_order)
        self.placeOrder(parent_id + 2, contract, stop_loss_order)
        self._register_bracket_orders(contract.symbol, [parent_id, parent_id + 1, parent_id + 2])
        return parent_id

    def close_position(self, contract: Contract) -> int:
        self._cancel_bracket_orders(contract.symbol)
        position = self.current_position(contract.symbol)
        if position == 0:
            raise RuntimeError(f"No open position found for {contract.symbol}")
        action = "SELL" if position > 0 else "BUY"
        return self.place_market_order(contract, action, int(abs(position)))


class MT5ConnectionApp:
    def __init__(self) -> None:
        self.available = mt5 is not None
        self.connected = False
        self._magic = 51001

    def connect(self) -> None:
        if not self.available:
            raise RuntimeError("MetaTrader5 package is not installed")
        if self.connected:
            return
        if not mt5.initialize():
            raise RuntimeError(f"MT5 initialize failed: {mt5.last_error()}")
        self.connected = True
        print("Connected to MetaTrader 5")
        info = mt5.terminal_info()
        if info is not None:
            trade_allowed = getattr(info, "trade_allowed", None)
            tradeapi_disabled = getattr(info, "tradeapi_disabled", None)
            print(
                f"MT5 terminal: trade_allowed={trade_allowed} tradeapi_disabled={tradeapi_disabled}"
            )
            if trade_allowed is False or tradeapi_disabled is True:
                raise RuntimeError(
                    "MT5 terminal is not allowing trading. Enable algorithmic trading / trading permission in the terminal."
                )

    def terminal_status(self) -> object | None:
        if not self.connected:
            return None
        return mt5.terminal_info()

    def shutdown(self) -> None:
        if self.available and self.connected:
            mt5.shutdown()
            self.connected = False

    def _ensure_symbol(self, symbol: str) -> None:
        info = mt5.symbol_info(symbol)
        if info is None:
            raise RuntimeError(f"MT5 symbol not found: {symbol}")
        if not info.visible:
            if not mt5.symbol_select(symbol, True):
                raise RuntimeError(f"MT5 could not select symbol: {symbol}")

    def _market_price(self, symbol: str, action: str) -> float:
        tick = mt5.symbol_info_tick(symbol)
        if tick is None:
            raise RuntimeError(f"MT5 tick not available for {symbol}")
        price = tick.ask if action == "BUY" else tick.bid
        if price <= 0:
            raise RuntimeError(f"MT5 invalid market price for {symbol}")
        return float(price)

    def place_bracket_market_order(
        self,
        symbol: str,
        action: str,
        volume: float,
        contract_size: float,
        tp_points: float,
        sl_points: float,
    ) -> int:
        if not self.connected:
            raise RuntimeError("MT5 is not connected")
        if volume <= 0:
            raise ValueError("Quantity must be positive")
        if contract_size <= 0:
            raise ValueError("MT5 contract size must be positive")
        if tp_points <= 0 or sl_points <= 0:
            raise ValueError("TP/SL points must be positive")

        self._ensure_symbol(symbol)
        volume = float(volume) * float(contract_size)
        price = self._market_price(symbol, action)
        if action == "BUY":
            tp = price + tp_points
            sl = price - sl_points
            order_type = mt5.ORDER_TYPE_BUY
        else:
            tp = price - tp_points
            sl = price + sl_points
            order_type = mt5.ORDER_TYPE_SELL

        request = {
            "action": mt5.TRADE_ACTION_DEAL,
            "symbol": symbol,
            "volume": float(volume),
            "type": order_type,
            "price": price,
            "sl": sl,
            "tp": tp,
            "deviation": 20,
            "magic": self._magic,
            "comment": "IB-equivalent bracket",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        result = mt5.order_send(request)
        if result is None:
            raise RuntimeError("MT5 order_send returned None")
        if result.retcode != mt5.TRADE_RETCODE_DONE:
            raise RuntimeError(f"MT5 order failed: retcode={result.retcode}, comment={result.comment}")
        print(f"Placing MT5 bracket order: {action} {symbol} volume={volume} TP={tp:.5f} SL={sl:.5f}")
        return int(result.order)

    def close_position(self, symbol: str) -> int:
        if not self.connected:
            raise RuntimeError("MT5 is not connected")
        self._ensure_symbol(symbol)

        positions = mt5.positions_get(symbol=symbol)
        if not positions:
            raise RuntimeError(f"No MT5 open position found for {symbol}")

        last_order = 0
        for position in positions:
            tick = mt5.symbol_info_tick(symbol)
            if tick is None:
                raise RuntimeError(f"MT5 tick not available for {symbol}")
            if position.type == mt5.POSITION_TYPE_BUY:
                order_type = mt5.ORDER_TYPE_SELL
                price = tick.bid
            else:
                order_type = mt5.ORDER_TYPE_BUY
                price = tick.ask

            request = {
                "action": mt5.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(position.volume),
                "type": order_type,
                "position": position.ticket,
                "price": float(price),
                "deviation": 20,
                "magic": self._magic,
                "comment": "Close position",
                "type_time": mt5.ORDER_TIME_GTC,
                "type_filling": mt5.ORDER_FILLING_IOC,
            }
            result = mt5.order_send(request)
            if result is None:
                raise RuntimeError("MT5 close order returned None")
            if result.retcode != mt5.TRADE_RETCODE_DONE:
                raise RuntimeError(f"MT5 close failed: retcode={result.retcode}, comment={result.comment}")
            last_order = int(result.order)

        return last_order


def load_config() -> IBConfig:
    parser = argparse.ArgumentParser(
        description="Request NQ 1-minute historical bars from Interactive Brokers using ibapi."
    )
    parser.add_argument("--host", default=os.getenv("IB_HOST", "192.168.1.104"))
    parser.add_argument("--port", type=int, default=int(os.getenv("IB_PORT", "7496")))
    parser.add_argument("--client-id", type=int, default=int(os.getenv("IB_CLIENT_ID", "9999")))
    parser.add_argument("--timeout", type=float, default=float(os.getenv("IB_TIMEOUT", "10")))
    parser.add_argument("--symbol", default=os.getenv("IB_SYMBOL", "MNQ"))
    parser.add_argument("--exchange", default=os.getenv("IB_EXCHANGE", "CME"))
    parser.add_argument("--currency", default=os.getenv("IB_CURRENCY", "USD"))
    parser.add_argument("--sec-type", default=os.getenv("IB_SEC_TYPE", "FUT"))
    parser.add_argument("--expiry", default=os.getenv("IB_EXPIRY"))
    parser.add_argument("--duration", default=os.getenv("IB_DURATION", "2 D"))
    parser.add_argument("--bar-size", default=os.getenv("IB_BAR_SIZE", "1 min"))
    parser.add_argument("--what-to-show", default=os.getenv("IB_WHAT_TO_SHOW", "TRADES"))
    parser.add_argument("--use-rth", type=int, default=int(os.getenv("IB_USE_RTH", "0")))
    parser.add_argument("--multiplier", default=os.getenv("IB_MULTIPLIER", "20"))
    parser.add_argument(
        "--keep-up-to-date",
        action=argparse.BooleanOptionalAction,
        default=os.getenv("IB_KEEP_UP_TO_DATE", "1") != "0",
    )
    args, _ = parser.parse_known_args()
    return IBConfig(
        host=args.host,
        port=args.port,
        client_id=args.client_id,
        timeout=args.timeout,
        symbol=args.symbol,
        exchange=args.exchange,
        currency=args.currency,
        sec_type=args.sec_type,
        expiry=args.expiry,
        duration=args.duration,
        bar_size=args.bar_size,
        what_to_show=args.what_to_show,
        use_rth=args.use_rth,
        keep_up_to_date=args.keep_up_to_date,
        multiplier=args.multiplier,
    )


def third_friday(year: int, month: int) -> date:
    first_day = date(year, month, 1)
    first_friday_offset = (4 - first_day.weekday()) % 7
    return date(year, month, 1 + first_friday_offset + 14)


def front_month_expiry(today: date | None = None) -> str:
    today = today or date.today()
    roll_cutoff = timedelta(days=4)
    for year in (today.year, today.year + 1):
        for month in (3, 6, 9, 12):
            if year == today.year and month < today.month:
                continue
            expiry_date = third_friday(year, month)
            if today <= expiry_date - roll_cutoff:
                return f"{year}{month:02d}"
    return f"{today.year + 1}03"


def get_multiplier_for_symbol(symbol: str) -> str:
    """Get the correct multiplier for a given futures symbol."""
    multiplier_map = {
        "NQ": "20",
        "MNQ": "2",
        "ES": "50",
        "MES": "5",
        "YM": "5",
        "MYM": "0.5",
        "RTY": "50",
        "M2K": "5",
    }
    return multiplier_map.get(symbol.upper(), "20")


def build_contract(config: IBConfig, symbol: str) -> Contract:
    contract = Contract()
    contract.symbol = symbol
    contract.secType = "FUT"
    contract.exchange = config.exchange
    contract.currency = config.currency
    contract.multiplier = get_multiplier_for_symbol(symbol)
    contract.tradingClass = symbol
    contract.lastTradeDateOrContractMonth = config.expiry or front_month_expiry()
    contract.includeExpired = False
    return contract


class TradingGUI:
    def __init__(self, root: tk.Tk, config: IBConfig) -> None:
        self.root = root
        self.config = config
        self.app = IBConnectionApp()
        self.mt5_app = MT5ConnectionApp()
        self.contract = build_contract(config, config.symbol)

        self.symbol_var = tk.StringVar(value=config.symbol)
        if config.symbol in ('NQ', 'nq','MNQ', 'mnq'):
            self.mt5_symbol_var = tk.StringVar(value="NAS100_SB")
        else:
            self.mt5_symbol_var = tk.StringVar(value=config.symbol)
        self.qty_var = tk.StringVar(value="1")
        self.mt5_contract_size_var = tk.StringVar(value="0.1")
        self.atr_var = tk.StringVar(value="10")
        self.reverse_order_var = tk.BooleanVar(value=False)
        self.reverse_order_lock_var = tk.BooleanVar(value=False)
        self.ib_send_var = tk.BooleanVar(value=False)
        self.mt5_send_var = tk.BooleanVar(value=False)
        self.tradovate_send_var = tk.BooleanVar(value=False)
        self.skip_rules_var = tk.BooleanVar(value=False)
        self.status_var = tk.StringVar(value="Connecting...")
        self.demo_status_var = tk.StringVar(value="")
        self.atr_display_var = tk.StringVar(value="ATR: --")
        self.open_positions = []
        self.browser_app = None
        self.browser_window = None
        self.browser_connected = False
        self.browser_name = ""
        self._browser_check_counter = 0
        self.reconnect_browser_button = None
        self._startup_time = datetime.now()
        self._allow_auto_update = False
        self._cached_contract = None
        self._cached_min_tick = None
        self._cached_tradovate_tab = None
        self._ib_connected = True
        self._ui_widgets = []
        self._consecutive_losses_today = 0  # Track consecutive losses for the current day

        self._init_trade_record()
        self._init_chart()
        self._initialize_drawdown_values()  # Temporarily initialize drawdown values

        self._build_ui()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._connect_and_load()
        self._load_open_positions()
        self._update_reverse_order_checkbox()
        self._poll_status()

    def _build_ui(self) -> None:
        self.root.title("IB Trader")
        self.root.resizable(False, False)
        self.root.attributes('-topmost', True)

        main = ttk.Frame(self.root, padding=12)
        main.grid(row=0, column=0, sticky="nsew")

        reverse_order_cb = ttk.Checkbutton(main, text="Reverse Order", variable=self.reverse_order_var)
        reverse_order_cb.grid(row=0, column=0, sticky="w")
        self._ui_widgets.append(reverse_order_cb)
        reverse_order_lock_cb = ttk.Checkbutton(main, text="Reverse Order Lock", variable=self.reverse_order_lock_var)
        reverse_order_lock_cb.grid(row=0, column=3, columnspan=2, sticky="w")
        self._ui_widgets.append(reverse_order_lock_cb)
        ttk.Label(main, text="ATR Mult").grid(row=0, column=1, sticky="w")
        atr_entry = ttk.Entry(main, textvariable=self.atr_var, width=12)
        atr_entry.grid(row=0, column=2, sticky="w")
        self._ui_widgets.append(atr_entry)

        ib_send_cb = ttk.Checkbutton(main, text="Send to IB", variable=self.ib_send_var)
        ib_send_cb.grid(row=1, column=0, sticky="w")
        self._ui_widgets.append(ib_send_cb)
        ttk.Label(main, text="IB Symbol", width=8).grid(row=1, column=1, sticky="w")
        symbol_entry = ttk.Entry(main, textvariable=self.symbol_var, width=12)
        symbol_entry.grid(row=1, column=2, sticky="w")
        symbol_entry.bind('<Return>', lambda e: self._refresh_symbol_data())
        self._ui_widgets.append(symbol_entry)
        ttk.Label(main, text="IB Qty").grid(row=1, column=3, sticky="w")
        qty_entry = ttk.Spinbox(
            main,
            textvariable=self.qty_var,
            width=12,
            from_=-1000000000,
            to=1000000000,
            increment=1,
        )
        qty_entry.grid(row=1, column=4, sticky="w")
        self._ui_widgets.append(qty_entry)

        mt5_send_cb = ttk.Checkbutton(main, text="Send to MT5", variable=self.mt5_send_var)
        mt5_send_cb.grid(row=2, column=0, sticky="w")
        self._ui_widgets.append(mt5_send_cb)
        ttk.Label(main, text="MT5 Symbol", width=8).grid(row=2, column=1, sticky="w")
        mt5_symbol_entry = ttk.Entry(main, textvariable=self.mt5_symbol_var, width=12)
        mt5_symbol_entry.grid(row=2, column=2, sticky="w")
        self._ui_widgets.append(mt5_symbol_entry)
        ttk.Label(main, text="MT5 Contract Size").grid(row=2, column=3, sticky="w")
        mt5_contract_size_entry = ttk.Spinbox(
            main,
            textvariable=self.mt5_contract_size_var,
            width=12,
            from_=-1000000000,
            to=1000000000,
            increment=0.1,
        )
        mt5_contract_size_entry.grid(row=2, column=4, sticky="w")
        self._ui_widgets.append(mt5_contract_size_entry)

        tradovate_send_cb = ttk.Checkbutton(main, text="Send to Tradovate/NinjaTrader", variable=self.tradovate_send_var)
        tradovate_send_cb.grid(row=3, column=0, columnspan=2, sticky="w")
        self._ui_widgets.append(tradovate_send_cb)
        skip_rules_cb = ttk.Checkbutton(main, text="Skip Rules (Send Same as Demo)", variable=self.skip_rules_var)
        skip_rules_cb.grid(row=3, column=3, columnspan=2, sticky="w")
        self._ui_widgets.append(skip_rules_cb)

        button_row = ttk.Frame(main)
        button_row.grid(row=4, column=0, columnspan=6, sticky="we", pady=(12, 8))
        buy_button = ttk.Button(
            button_row,
            text="Buy",
            command=lambda: self._send_order("BUY"),
        )
        buy_button.grid(row=0, column=0, padx=(0, 8))
        self._ui_widgets.append(buy_button)
        sell_button = ttk.Button(
            button_row,
            text="Sell",
            command=lambda: self._send_order("SELL"),
        )
        sell_button.grid(row=0, column=1, padx=(0, 8))
        self._ui_widgets.append(sell_button)
        close_all_button = ttk.Button(
            button_row,
            text="Close All",
            command=self._close_all,
        )
        close_all_button.grid(row=0, column=2)
        self._ui_widgets.append(close_all_button)
        self.reconnect_browser_button = ttk.Button(
            button_row,
            text="Reconnect Browser",
            command=self._connect_browser,
        )
        self.reconnect_browser_button.grid(row=0, column=3, padx=(8, 0))
        self._ui_widgets.append(self.reconnect_browser_button)

        ttk.Label(main, textvariable=self.atr_display_var).grid(row=5, column=0, columnspan=6, sticky="w", pady=(8, 0))
        ttk.Label(main, textvariable=self.demo_status_var).grid(row=6, column=0, columnspan=6, sticky="w", pady=(4, 0))
        
        # Separate Live status with different color
        status_frame = ttk.Frame(main)
        status_frame.grid(row=7, column=0, columnspan=6, sticky="w", pady=(4, 0))
        self.live_status_label = tk.Label(status_frame, textvariable=self.status_var, fg="green", font=('TkDefaultFont', 9, 'bold'))
        self.live_status_label.pack(anchor="w")

        # Open Positions Table
        ttk.Label(main, text="Open Positions", font=('TkDefaultFont', 10, 'bold')).grid(row=8, column=0, columnspan=6, sticky="w", pady=(16, 8))
        
        table_frame = ttk.Frame(main)
        table_frame.grid(row=9, column=0, columnspan=6, sticky="nsew")
        
        columns = ("date", "time", "ticker", "side", "open_price", "tp", "sl", "qty", "demo")
        self.positions_tree = ttk.Treeview(table_frame, columns=columns, show="headings", height=6, selectmode="extended")
        
        self.positions_tree.heading("date", text="Date")
        self.positions_tree.heading("time", text="Time")
        self.positions_tree.heading("ticker", text="Ticker")
        self.positions_tree.heading("side", text="Side")
        self.positions_tree.heading("open_price", text="Open Price")
        self.positions_tree.heading("tp", text="TP")
        self.positions_tree.heading("sl", text="SL")
        self.positions_tree.heading("qty", text="Qty")
        self.positions_tree.heading("demo", text="Bet")
        
        self.positions_tree.column("date", width=80)
        self.positions_tree.column("time", width=70)
        self.positions_tree.column("ticker", width=60)
        self.positions_tree.column("side", width=50)
        self.positions_tree.column("open_price", width=80)
        self.positions_tree.column("tp", width=70)
        self.positions_tree.column("sl", width=70)
        self.positions_tree.column("qty", width=50)
        self.positions_tree.column("demo", width=70)
        
        scrollbar = ttk.Scrollbar(table_frame, orient="vertical", command=self.positions_tree.yview)
        self.positions_tree.configure(yscrollcommand=scrollbar.set)
        
        self.positions_tree.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        
        # Add right-click context menu for copying cell values
        self.context_menu = tk.Menu(self.root, tearoff=0)
        self.context_menu.add_command(label="Copy", command=self._copy_cell_value)
        self.positions_tree.bind("<Button-3>", self._show_context_menu)
        
        # Add dropdown for result selection
        self.result_var = tk.StringVar(value="")
        result_dropdown = ttk.Combobox(main, textvariable=self.result_var, values=["", "TP", "SL"], state="readonly", width=10)
        result_dropdown.grid(row=10, column=0, sticky="w", pady=(8, 0))
        self._ui_widgets.append(result_dropdown)
        update_result_button = ttk.Button(main, text="Update Result", command=self._update_selected_result)
        update_result_button.grid(row=10, column=1, sticky="w", padx=(8, 0), pady=(8, 0))
        self._ui_widgets.append(update_result_button)
        delete_button = ttk.Button(main, text="Delete Selected", command=self._delete_selected_trades)
        delete_button.grid(row=10, column=2, sticky="w", padx=(8, 0), pady=(8, 0))
        self._ui_widgets.append(delete_button)

        # Chart button
        chart_button = ttk.Button(main, text="Show Equity Chart", command=self._show_chart_window)
        chart_button.grid(row=11, column=0, columnspan=6, sticky="w", pady=(12, 0))
        self._ui_widgets.append(chart_button)

    def _set_ui_widgets_state(self, state: str) -> None:
        """Enable or disable all UI widgets."""
        for widget in self._ui_widgets:
            try:
                widget.config(state=state)
            except:
                pass  # Some widgets may not support state

    def _check_ib_connection(self) -> bool:
        """Check if IB connection is still active."""
        if not self.app.isConnected():
            return False
        # Also check if connected_event is still set (it gets cleared on disconnection)
        if not self.app.connected_event.is_set():
            return False
        return True

    def _init_trade_record(self) -> None:
        self.trade_record_dir = "trade_record"
        os.makedirs(self.trade_record_dir, exist_ok=True)
        self.trade_record_file = os.path.join(
            self.trade_record_dir,
            f"trades_{datetime.now().strftime('%Y')}.csv"
        )
        self.trade_backup_file = os.path.join(
            self.trade_record_dir,
            "trades_backup.csv"
        )
        self._ensure_trade_record_headers()
        self._ensure_backup_headers()

    def _init_chart(self) -> None:
        """Initialize the matplotlib figure for equity chart."""
        self.chart_figure = Figure(figsize=(10, 6), dpi=100)
        # Create single subplot for demo value and equity curve
        self.chart_ax = self.chart_figure.add_subplot(111)
        self.chart_ax.set_title("Equity Curve")
        self.chart_ax.set_xlabel("Date")
        self.chart_ax.set_ylabel("Value")
        self.chart_ax.grid(True)
        
        self.chart_figure.tight_layout()
        self.chart_window = None
        self.chart_canvas = None
        self.chart_sec_ax = None

    def _show_chart_window(self) -> None:
        """Show or update the equity chart window."""
        if self.chart_window is None or not tk.Toplevel.winfo_exists(self.chart_window):
            self.chart_window = tk.Toplevel(self.root)
            self.chart_window.title("Equity Curve Chart")
            self.chart_window.geometry("800x600")
            
            self.chart_canvas = FigureCanvasTkAgg(self.chart_figure, master=self.chart_window)
            self.chart_canvas.draw()
            self.chart_canvas.get_tk_widget().pack(fill=tk.BOTH, expand=True)
        
        self._update_chart()

    def _update_chart(self) -> None:
        """Update the chart with latest data from CSV."""
        if not os.path.exists(self.trade_record_file):
            print(f"Chart: Trade record file does not exist: {self.trade_record_file}")
            return
        
        print(f"Chart: Loading data from {self.trade_record_file}")
        
        # Load data from CSV - only include rows with valid calculated fields
        trade_numbers = []
        dates = []
        demo_values = []
        sma_5_values = []
        equity_curve_values = []
        drawdown_values = []
        signal_values = []
        
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            trade_count = 0
            for row in reader:
                date_str = row.get('date', '')
                demo_value_str = row.get('demo_value', '0')
                sma_5_str = row.get('5_sma', '0')
                equity_curve_str = row.get('equity_curve_trading_value', '0')
                drawdown_str = row.get('drawdown', '0')
                signal_str = row.get('signal', '0')
                
                # Skip rows without date
                if not date_str or not str(date_str).strip():
                    continue
                
                trade_count += 1
                demo_value = float(demo_value_str) if demo_value_str and str(demo_value_str).strip() else 0.0
                sma_5 = float(sma_5_str) if sma_5_str and str(sma_5_str).strip() else 0.0
                equity_curve = float(equity_curve_str) if equity_curve_str and str(equity_curve_str).strip() else 0.0
                drawdown = float(drawdown_str) if drawdown_str and str(drawdown_str).strip() else 0.0
                signal = float(signal_str) if signal_str and str(signal_str).strip() else 0.0
                
                trade_numbers.append(trade_count)
                dates.append(date_str)
                demo_values.append(demo_value)
                sma_5_values.append(sma_5)
                equity_curve_values.append(equity_curve)
                drawdown_values.append(drawdown)
                signal_values.append(signal)
        
        
        # Clear and replot
        self.chart_ax.clear()
        self.chart_ax.set_title("Equity Curve")
        self.chart_ax.set_xlabel("Date")
        self.chart_ax.set_ylabel("Value")
        self.chart_ax.grid(True)
        
        if demo_values:
            self.chart_ax.plot(trade_numbers, demo_values, label='Demo Value (Profit/Loss)', color='blue', linewidth=1)
        
        if equity_curve_values:
            self.chart_ax.plot(trade_numbers, equity_curve_values, label='Equity Curve Trading Value', color='green', linewidth=1)
        
        if drawdown_values:
            # Plot drawdown as grey area chart
            self.chart_ax.fill_between(trade_numbers, drawdown_values, 0, color='grey', alpha=0.3, label='Drawdown')
        
        self.chart_ax.legend()
        
        
        # Show dates below the chart and trade numbers above it.
        if dates and trade_numbers:
            if self.chart_sec_ax is not None:
                self.chart_sec_ax.remove()

            tick_step = max(1, (len(dates) + 9) // 10)
            date_indices = list(range(0, len(dates), tick_step))
            if date_indices[-1] != len(dates) - 1:
                date_indices.append(len(dates) - 1)
            date_ticks = [trade_numbers[index] for index in date_indices]
            date_labels = [dates[index] for index in date_indices]
            self.chart_ax.set_xticks(date_ticks)
            self.chart_ax.set_xticklabels(date_labels, rotation=45, ha='right', fontsize=8)

            sec_ax = self.chart_ax.twiny()
            sec_ax.set_xlabel("Trade Number")
            sec_ax.set_xlim(self.chart_ax.get_xlim())
            from matplotlib.ticker import MaxNLocator
            sec_ax.xaxis.set_major_locator(MaxNLocator(nbins=10, integer=True))
            self.chart_sec_ax = sec_ax
        
        if self.chart_canvas:
            self.chart_canvas.draw()

    def _update_reverse_order_checkbox(self) -> None:
        """Update Reverse Order checkbox based on win-loss-counter logic."""
        # Skip update if locked
        if self.reverse_order_lock_var.get():
            return
        
        # Load trade records to check consecutive losses and last trade result
        rows = []
        if os.path.exists(self.trade_record_file):
            with open(self.trade_record_file, 'r', newline='') as f:
                reader = csv.DictReader(f)
                rows = list(reader)
        
        if rows:
            today = date.today().strftime('%Y-%m-%d')
            is_trade, _, reason = determine_trade_decision(rows, target_date=today)
            
            # Sync checkbox with win-loss-counter logic
            # Check if reverse (is_trade = -1, last loss rule)
            if is_trade == -1 and reason == "LAST-LOSS":
                self.reverse_order_var.set(True)
            else:
                # Uncheck for follow trade (is_trade = 1) or no trade (is_trade = 0)
                self.reverse_order_var.set(False)
        else:
            # No trades yet, uncheck
            self.reverse_order_var.set(False)

    def _ensure_trade_record_headers(self) -> None:
        self.trade_record_fieldnames = [
            "date",
            "create_time",
            "trade_number",
            "ticker",
            "open_price",
            "take_profit",
            "stoploss",
            "quantity",
            "result",
            "side",
            "multiplier",
            "bet",
            "commission",
            "profit_loss",
            "demo_value",
            "5_sma",
            "signal",
            "is_trade",
            "equity_curve_trading_value",
            "drawdown",
            "remark",
            "reverse_mode"
        ]
        if not os.path.exists(self.trade_record_file):
            with open(self.trade_record_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(self.trade_record_fieldnames)
    
    def _ensure_backup_headers(self) -> None:
        headers = [
            "date",
            "create_time",
            "trade_number",
            "ticker",
            "open_price",
            "take_profit",
            "stoploss",
            "quantity",
            "result",
            "side",
            "multiplier",
            "bet",
            "commission",
            "profit_loss",
            "demo_value",
            "remark",
            "reverse_mode"
        ]
        if not os.path.exists(self.trade_backup_file):
            with open(self.trade_backup_file, 'w', newline='') as f:
                writer = csv.writer(f)
                writer.writerow(headers)

    def _get_commission(self, ticker: str) -> float:
        """Get round-trip commission for the given ticker."""
        commission_map = {
            "YM": 3.1,
            "ES": 3.1,
            "NQ": 3.1,
            "RTY": 3.1,
            "MYM": 1.04,
            "MES": 1.04,
            "MNQ": 1.04,
            "M2K": 1.04,
        }
        return commission_map.get(ticker, 0.0)

    def _get_multiplier(self, ticker: str) -> float:
        """Get multiplier for the given ticker."""
        multiplier_map = {
            "NQ": 20,
            "MNQ": 2,
            "ES": 50,
            "MES": 5,
            "YM": 5,
            "MYM": 0.5,
            "RTY": 50,
            "M2K": 5,
        }
        return multiplier_map.get(ticker, 20)

    def _record_trade(
        self,
        ticker: str,
        open_price: float,
        take_profit: float,
        stoploss: float,
        quantity: int,
        side: str,
        demo_value: str,
        remark: str = "",
        reverse_mode: bool = False
    ) -> None:
        # Calculate bet as max(tp_distance, sl_distance) * quantity * multiplier
        tp_distance = abs(take_profit - open_price)
        sl_distance = abs(stoploss - open_price)
        multiplier = self._get_multiplier(ticker)
        bet = max(tp_distance, sl_distance) * quantity * multiplier

        # Get commission
        commission = self._get_commission(ticker)

        # Calculate cumulative demo_value (running total of profit_loss)
        cumulative_demo_value = self._get_cumulative_demo_value()

        # Calculate trade number
        trade_number = self._get_next_trade_number()

        row = [
            datetime.now().strftime('%Y-%m-%d'),
            datetime.now().strftime('%H:%M:%S'),
            trade_number,
            ticker,
            round(open_price, 2),
            round(take_profit, 2),
            round(stoploss, 2),
            quantity,
            "",  # result
            side,
            multiplier,
            round(bet, 2),  # bet
            round(commission, 2),  # commission
            "",  # profit_loss
            round(cumulative_demo_value, 2),  # demo_value (win/loss counter)
            "",  # 5_sma
            "",  # signal
            "",  # is_trade
            "",  # equity_curve_trading_value
            "",  # drawdown
            remark,
            "1" if reverse_mode else "0"  # reverse_mode
        ]
        with open(self.trade_record_file, 'a', newline='') as f:
            writer = csv.writer(f)
            writer.writerow(row)
        self._load_open_positions()

    def _get_next_trade_number(self) -> int:
        """Calculate the next trade number based on existing records."""
        if not os.path.exists(self.trade_record_file):
            return 1
        
        count = 0
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                count += 1
        return count + 1

    def _get_cumulative_demo_value(self) -> float:
        """Calculate win/loss counter from all completed trades (+1 for win, -1 for loss)."""
        if not os.path.exists(self.trade_record_file):
            return 0.0
        
        win_loss_count = 0.0
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                profit_loss = row.get('profit_loss', '').strip()
                result = row.get('result', '').strip()
                if profit_loss and result:
                    try:
                        # +1 for winner (TP), -1 for loser (SL)
                        if result == 'TP':
                            win_loss_count += 1
                        elif result == 'SL':
                            win_loss_count -= 1
                    except ValueError:
                        pass
        return win_loss_count

    def _calculate_5_sma(self, demo_values: list[float]) -> float:
        """Calculate 5-period simple moving average of demo_values."""
        if len(demo_values) < 5:
            return 0.0
        return sum(demo_values[-5:]) / 5

    def _recalculate_derived_fields(self, rows: list[dict]) -> list[dict]:
        """Recalculate all derived fields (demo_value, 5_sma, signal, is_trade, equity_curve_trading_value) for all rows."""
        # Ensure reverse_mode field exists in all rows (for backward compatibility)
        for row in rows:
            if 'reverse_mode' not in row:
                row['reverse_mode'] = '0'

        # Calculate demo_value (cumulative profit_loss), signal (win/loss counter), and 5_sma
        win_loss_count = 0.0  # This is the Signal (win/loss counter)
        cumulative_profit_loss = 0.0  # This is the Demo Value (cumulative profit/loss)
        signals = []
        
        for i, row in enumerate(rows):
            # Demo Value = cumulative profit/loss
            profit_loss_str = row.get('profit_loss', 0)
            if isinstance(profit_loss_str, str):
                profit_loss_str = profit_loss_str.strip()
            profit_loss = float(profit_loss_str) if profit_loss_str else 0.0
            cumulative_profit_loss += profit_loss
            row['demo_value'] = round(cumulative_profit_loss, 2)
            
            # Signal = win/loss counter (+1 for TP, -1 for SL)
            result = row.get('result', '')
            if isinstance(result, str):
                result = result.strip()
            if result:
                if result == 'TP':
                    win_loss_count += 1
                elif result == 'SL':
                    win_loss_count -= 1
            row['signal'] = round(win_loss_count, 2)
            signals.append(win_loss_count)
            
            # 5 SMA = 5-period simple moving average of Signal
            if i >= 4:  # Need at least 5 data points (0-indexed)
                row['5_sma'] = round(self._calculate_5_sma(signals[:i+1]), 2)
            else:
                row['5_sma'] = ''
        
        # Calculate is_trade for each row using shared logic
        for i, row in enumerate(rows):
            # Determine trade decision using shared logic
            is_trade, quantity_multiplier, _ = determine_trade_decision(rows, i)
            row['is_trade'] = is_trade
        
        # Calculate equity_curve_trading_value for each row using shared logic
        equity_curve_value = 0.0
        for i, row in enumerate(rows):
            # Determine trade decision using shared logic
            is_trade, quantity_multiplier, _ = determine_trade_decision(rows, i)
            
            profit_loss_str = row.get('profit_loss', 0)
            if isinstance(profit_loss_str, str):
                profit_loss_str = profit_loss_str.strip()
            profit_loss = float(profit_loss_str) if profit_loss_str else 0.0
            commission_str = row.get('commission', 0)
            if isinstance(commission_str, str):
                commission_str = commission_str.strip()
            commission = float(commission_str) if commission_str else 0.0
            
            # Only calculate equity curve if orders are placed (is_trade != 0)
            if is_trade == 1:
                # Follow trade: add profit_loss
                equity_curve_trading_value = equity_curve_value + (profit_loss * quantity_multiplier)
            elif is_trade == -1:
                # Reverse trade: subtract profit_loss and 2*commission
                equity_curve_trading_value = equity_curve_value - (profit_loss * quantity_multiplier) - (2 * commission * quantity_multiplier)
            else:
                # No trade: no change
                equity_curve_trading_value = equity_curve_value
            
            equity_curve_value = equity_curve_trading_value
            row['equity_curve_trading_value'] = round(equity_curve_trading_value, 2)
        
        # Calculate drawdown for each row
        peak_value = 0.0
        for i, row in enumerate(rows):
            equity_curve_str = row.get('equity_curve_trading_value', 0)
            equity_curve_value = float(equity_curve_str) if equity_curve_str and str(equity_curve_str).strip() else 0.0
            peak_value = max(peak_value, equity_curve_value)
            drawdown = equity_curve_value - peak_value  # Negative when in drawdown
            row['drawdown'] = round(drawdown, 2)
        
        return rows

    def _get_latest_closed_trade_signal_and_sma(self) -> tuple[float, float]:
        """Get the latest signal and 5_sma from the most recent closed trade."""
        if not os.path.exists(self.trade_record_file):
            return 0.0, 0.0
        
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            if rows:
                # Find the most recent row with valid 5_sma (closed trade)
                for row in reversed(rows):
                    sma_5_str = row.get('5_sma', '0')
                    if sma_5_str and str(sma_5_str).strip():
                        signal_str = row.get('signal', '0')
                        latest_signal = float(signal_str) if signal_str and str(signal_str).strip() else 0.0
                        latest_sma_5 = float(sma_5_str)
                        return latest_signal, latest_sma_5
        
        return 0.0, 0.0

    def _initialize_drawdown_values(self) -> None:
        """Initialize drawdown values for existing trades that don't have them."""
        if not os.path.exists(self.trade_record_file):
            return

        # Read all rows from CSV
        rows = []

        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Migrate old field name tradovate_reverse_mode to reverse_mode
                if 'tradovate_reverse_mode' in row and 'reverse_mode' not in row:
                    row['reverse_mode'] = row['tradovate_reverse_mode']
                    del row['tradovate_reverse_mode']
                rows.append(row)

        # Always recalculate all derived fields (including drawdown) to ensure correct values
        rows = self._recalculate_derived_fields(rows)

        # Write updated rows back to CSV
        with open(self.trade_record_file, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=self.trade_record_fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        print(f"Recalculated drawdown values for {len(rows)} rows")

    def _load_open_positions(self) -> None:
        """Load open positions from CSV file (trades with empty result)."""
        self.open_positions = []
        self.positions_tree.delete(*self.positions_tree.get_children())

        if not os.path.exists(self.trade_record_file):
            return

        # Get the latest signal and 5_sma from the most recent closed trade
        latest_signal, latest_sma_5 = self._get_latest_closed_trade_signal_and_sma()

        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Migrate old field name tradovate_reverse_mode to reverse_mode
                if 'tradovate_reverse_mode' in row and 'reverse_mode' not in row:
                    row['reverse_mode'] = row['tradovate_reverse_mode']
                # Only show trades with empty result (open positions)
                if not row.get('result', '').strip():
                    self.open_positions.append(row)
                    
                    self.positions_tree.insert("", "end", values=(
                        row.get('date', ''),
                        row.get('create_time', ''),
                        row.get('ticker', ''),
                        row.get('side', ''),
                        row.get('open_price', ''),
                        row.get('take_profit', ''),
                        row.get('stoploss', ''),
                        row.get('quantity', ''),
                        row.get('bet', '')
                    ))

    def _check_tp_sl_hits(self, high_price: float, low_price: float) -> list[dict]:
        """Check if high or low price hits TP/SL for any open positions."""
        hit_positions = []
        
        for position in self.open_positions:
            try:
                tp = float(position.get('take_profit', 0))
                sl = float(position.get('stoploss', 0))
                side = position.get('side', '')
                
                if side == 'BUY':
                    # For BUY: TP is above, SL is below
                    if high_price >= tp:
                        hit_positions.append((position, 'TP'))
                    elif low_price <= sl:
                        hit_positions.append((position, 'SL'))
                elif side == 'SELL':
                    # For SELL: TP is below, SL is above
                    if low_price <= tp:
                        hit_positions.append((position, 'TP'))
                    elif high_price >= sl:
                        hit_positions.append((position, 'SL'))
            except (ValueError, TypeError):
                continue
        
        return hit_positions

    def _auto_update_position_result(self, position: dict, result: str) -> None:
        """Auto-update the result for a position when TP/SL is hit."""
        # Only allow auto-update after startup to avoid unrealistic updates from historical data
        if not self._allow_auto_update:
            return

        # Read all rows from CSV
        rows = []
        updated = False
        updated_row = None

        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Check if this row matches the position
                if (row.get('date') == position.get('date') and
                    row.get('create_time') == position.get('create_time') and
                    row.get('ticker') == position.get('ticker') and
                    not row.get('result', '').strip()):

                    # Update the result
                    row['result'] = result

                    # Calculate profit_loss
                    open_price = float(row.get('open_price', 0))
                    take_profit = float(row.get('take_profit', 0))
                    stoploss = float(row.get('stoploss', 0))
                    quantity = int(row.get('quantity', 0))
                    side = row.get('side', '')
                    multiplier = float(row.get('multiplier', 1))
                    commission = float(row.get('commission', 0))

                    if result == "TP":
                        exit_price = take_profit
                    else:  # SL
                        exit_price = stoploss

                    if side == "BUY":
                        gross_profit = (exit_price - open_price) * quantity * multiplier
                    else:  # SELL
                        gross_profit = (open_price - exit_price) * quantity * multiplier

                    profit_loss = gross_profit - commission
                    row['profit_loss'] = round(profit_loss, 2)
                    updated = True
                    updated_row = row  # Track the row that was updated

                rows.append(row)

        if not updated:
            return

        # Send close order to Tradovate if checkbox is checked AND position was sent to Tradovate
        if self.tradovate_send_var.get() and updated_row and "Tradovate" in updated_row.get('remark', ''):
            print(f"Auto-closing position on Tradovate: {updated_row.get('ticker')} {result}")
            reverse_str = updated_row.get('reverse_mode', updated_row.get('tradovate_reverse_mode', '0')).strip()
            reverse = reverse_str == "1"
            self._send_tradovate_shortcut("CLOSE", quantity_multiplier=1, position_side=updated_row.get('side'), reverse_mode=reverse)

        # Recalculate all derived fields
        rows = self._recalculate_derived_fields(rows)

        # Write updated rows back to CSV
        with open(self.trade_record_file, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=self.trade_record_fieldnames)
            writer.writeheader()
            writer.writerows(rows)

        # Append only the newly completed trade to backup file (only raw trade fields, no equity curve strategy fields)
        if updated and updated_row:
            backup_headers = [
                "date", "create_time", "trade_number", "ticker", "open_price",
                "take_profit", "stoploss", "quantity", "result", "side",
                "multiplier", "bet", "commission", "profit_loss", "demo_value", "remark", "reverse_mode"
            ]
            backup_row = {k: updated_row.get(k, '') for k in backup_headers}
            with open(self.trade_backup_file, 'a', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=backup_headers)
                writer.writerow(backup_row)

        # Refresh the table
        self._load_open_positions()

        # Update chart if window is open
        if self.chart_window is not None and tk.Toplevel.winfo_exists(self.chart_window):
            self.root.after(100, self._update_chart)

        # Update reverse order checkbox based on latest signal vs 5 SMA
        self._update_reverse_order_checkbox()

        print(f"Auto-updated position {position.get('ticker')} to {result}")

    def _show_context_menu(self, event) -> None:
        """Show context menu when right-clicking on a cell."""
        # Select the item under the cursor
        item = self.positions_tree.identify_row(event.y)
        if item:
            self.positions_tree.selection_set(item)
            self.context_menu.post(event.x_root, event.y_root)

    def _copy_cell_value(self) -> None:
        """Copy the value of the selected cell to clipboard."""
        selected_items = self.positions_tree.selection()
        if not selected_items:
            return
        
        item = selected_items[0]
        values = self.positions_tree.item(item)['values']
        
        # Get the column that was clicked
        column = self.positions_tree.identify_column(self.positions_tree.winfo_pointerx() - self.positions_tree.winfo_rootx())
        if column:
            col_index = int(column[1:]) - 1  # Convert '#1' to 0, '#2' to 1, etc.
            if 0 <= col_index < len(values):
                value = str(values[col_index])
                self.root.clipboard_clear()
                self.root.clipboard_append(value)
                print(f"Copied to clipboard: {value}")

    def _update_selected_result(self) -> None:
        """Update the result column for the selected trade(s) in the CSV file."""
        selected_items = self.positions_tree.selection()
        if not selected_items:
            messagebox.showwarning("No Selection", "Please select a trade from the table first.")
            return
        
        result_value = self.result_var.get()
        if not result_value:
            messagebox.showwarning("No Result", "Please select TP or SL from the dropdown.")
            return
        
        # Collect selected trade identifiers
        selected_trades = []
        for item in selected_items:
            item_values = self.positions_tree.item(item)['values']
            selected_trades.append({
                'date': item_values[0],
                'time': item_values[1],
                'ticker': item_values[2]
            })
        
        # Read all rows from CSV
        rows = []
        updated_count = 0
        updated_rows = []
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Check if this row matches any selected trade
                for selected in selected_trades:
                    if (row.get('date') == selected['date'] and 
                        row.get('create_time') == selected['time'] and 
                        row.get('ticker') == selected['ticker'] and 
                        not row.get('result', '').strip()):
                        row['result'] = result_value
                        
                        # Calculate profit_loss
                        open_price = float(row.get('open_price', 0))
                        take_profit = float(row.get('take_profit', 0))
                        stoploss = float(row.get('stoploss', 0))
                        quantity = int(row.get('quantity', 0))
                        side = row.get('side', '')
                        multiplier = float(row.get('multiplier', 1))
                        commission = float(row.get('commission', 0))
                        
                        if result_value == "TP":
                            exit_price = take_profit
                        else:  # SL
                            exit_price = stoploss
                        
                        if side == "BUY":
                            gross_profit = (exit_price - open_price) * quantity * multiplier
                        else:  # SELL
                            gross_profit = (open_price - exit_price) * quantity * multiplier
                        
                        profit_loss = gross_profit - commission
                        row['profit_loss'] = round(profit_loss, 2)
                        
                        updated_count += 1
                        updated_rows.append(row)  # Track the rows that were updated
                        break  # Only update once per row
                rows.append(row)
        
        if updated_count == 0:
            messagebox.showerror("Error", "Could not find the selected trade(s) in the CSV file.")
            return
        
        # Recalculate all derived fields
        rows = self._recalculate_derived_fields(rows)
        
        # Write updated rows back to CSV
        with open(self.trade_record_file, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=self.trade_record_fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        
        # Append only the newly completed trades to backup file (only raw trade fields, no equity curve strategy fields)
        backup_headers = [
            "date", "create_time", "trade_number", "ticker", "open_price",
            "take_profit", "stoploss", "quantity", "result", "side",
            "multiplier", "bet", "commission", "profit_loss", "demo_value", "remark"
        ]
        for updated_row in updated_rows:
            backup_row = {k: updated_row.get(k, '') for k in backup_headers}
            with open(self.trade_backup_file, 'a', newline='') as f:
                writer = csv.DictWriter(f, fieldnames=backup_headers)
                writer.writerow(backup_row)
        
        # Refresh the table
        self._load_open_positions()
        self.result_var.set("")  # Reset dropdown
        
        # Update chart if window is open - schedule after delay to ensure CSV is flushed
        if self.chart_window is not None and tk.Toplevel.winfo_exists(self.chart_window):
            self.root.after(100, self._update_chart)
        
        # Update reverse order checkbox based on latest signal vs 5 SMA
        self._update_reverse_order_checkbox()
        
        messagebox.showinfo("Success", f"Updated {updated_count} trade(s) to {result_value}")

    def _delete_selected_trades(self) -> None:
        """Delete the selected trade(s) from the CSV file."""
        selected_items = self.positions_tree.selection()
        if not selected_items:
            messagebox.showwarning("No Selection", "Please select a trade(s) from the table first.")
            return
        
        # Confirm deletion
        if not messagebox.askyesno("Confirm Delete", f"Are you sure you want to delete {len(selected_items)} trade(s)?"):
            return
        
        # Collect selected trade identifiers
        selected_trades = []
        for item in selected_items:
            item_values = self.positions_tree.item(item)['values']
            selected_trades.append({
                'date': item_values[0],
                'time': item_values[1],
                'ticker': item_values[2]
            })
        
        # Read all rows from CSV
        rows = []
        deleted_count = 0
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Check if this row matches any selected trade
                should_delete = False
                for selected in selected_trades:
                    if (row.get('date') == selected['date'] and 
                        row.get('create_time') == selected['time'] and 
                        row.get('ticker') == selected['ticker']):
                        should_delete = True
                        deleted_count += 1
                        break
                
                if not should_delete:
                    rows.append(row)
        
        if deleted_count == 0:
            messagebox.showerror("Error", "Could not find the selected trade(s) in the CSV file.")
            return
        
        # Recalculate all derived fields after deletion
        rows = self._recalculate_derived_fields(rows)
        
        # Write updated rows back to CSV
        with open(self.trade_record_file, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=self.trade_record_fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        
        # Refresh the table
        self._load_open_positions()
        
        # Update chart if window is open
        if self.chart_window is not None and tk.Toplevel.winfo_exists(self.chart_window):
            self.root.after(100, self._update_chart)
        
        # Update reverse order checkbox based on latest signal vs 5 SMA
        self._update_reverse_order_checkbox()
        
        messagebox.showinfo("Success", f"Deleted {deleted_count} trade(s)")

    def _refresh_symbol_data(self) -> None:
        """Refresh data from IB when symbol changes."""
        try:
            symbol = self.symbol_var.get().strip()
            if not symbol:
                messagebox.showwarning("Invalid Symbol", "Please enter a valid symbol.")
                return
            
            # Update MT5 symbol mapping if needed
            if symbol.upper() in ('NQ', 'MNQ'):
                self.mt5_symbol_var.set("NAS100_SB")
            else:
                self.mt5_symbol_var.set(symbol)
            
            # Cancel previous historical data request to avoid duplicate ticker ID error
            self.app.cancelHistoricalData(2001)
            
            # Rebuild contract with new symbol
            self.contract = build_contract(self.config, symbol)
            
            # Request min tick and cache it
            min_tick = self.app.request_contract_min_tick(2002, self.contract, self.config.timeout)
            self._cached_contract = self.contract
            self._cached_min_tick = min_tick
            
            # Clear existing bars
            self.app._bars = []
            self.app._last_atr = 0.0
            self.app._last_close = 0.0
            self.app._last_high = 0.0
            self.app._last_low = 0.0
            
            # Request new contract details and historical data
            print(
                f"Updated contract: symbol={self.contract.symbol} secType={self.contract.secType} "
                f"expiry={self.contract.lastTradeDateOrContractMonth}"
            )
            self.app.reqHistoricalData(
                2001,
                self.contract,
                "",
                self.config.duration,
                self.config.bar_size,
                self.config.what_to_show,
                self.config.use_rth,
                1,
                self.config.keep_up_to_date,
                [],
            )
            self.status_var.set(f"Loading historical bars for {symbol}...")
            self.atr_display_var.set("ATR: --")
            
        except Exception as exc:
            messagebox.showerror("Symbol Update Error", str(exc))

    def _connect_and_load(self) -> None:
        print(
            f"Connecting to IB TWS/Gateway at {self.config.host}:{self.config.port} "
            f"with client id {self.config.client_id}..."
        )
        self.app.connect(self.config.host, self.config.port, self.config.client_id)
        thread = threading.Thread(target=self.app.run, daemon=True)
        thread.start()

        if not self.app.connected_event.wait(self.config.timeout):
            messagebox.showerror("IB connection", "Timed out waiting for IB handshake.")
            self.root.after(0, self.root.destroy)
            return

        if self.mt5_app.available:
            try:
                self.mt5_app.connect()
            except Exception as exc:
                messagebox.showwarning("MT5 connection", str(exc))

        # Connect to browser after IB and MT5 are connected
        self._connect_browser()

        self.contract = build_contract(self.config, self.symbol_var.get().strip() or self.config.symbol)
        self.app.request_positions(self.config.timeout)
        min_tick = self.app.request_contract_min_tick(2002, self.contract, self.config.timeout)
        self._cached_contract = self.contract
        self._cached_min_tick = min_tick
        print(
            f"Resolved contract: symbol={self.contract.symbol} secType={self.contract.secType} "
            f"expiry={self.contract.lastTradeDateOrContractMonth}"
        )
        self.app.reqHistoricalData(
            2001,
            self.contract,
            "",
            self.config.duration,
            self.config.bar_size,
            self.config.what_to_show,
            self.config.use_rth,
            1,
            self.config.keep_up_to_date,
            [],
        )
        self.status_var.set("Loading historical bars...")

    def _poll_status(self) -> None:
        # Check IB connection status
        ib_connected = self._check_ib_connection()
        
        if ib_connected and not self._ib_connected:
            # IB reconnected
            self._ib_connected = True
            self._set_ui_widgets_state("normal")
            self.live_status_label.config(fg="green")
            print("IB reconnected")
        elif not ib_connected and self._ib_connected:
            # IB disconnected
            self._ib_connected = False
            self._set_ui_widgets_state("disabled")
            self.status_var.set("DISCONNECTED - IB TWS closed or restarted")
            self.live_status_label.config(fg="red")
            self.atr_display_var.set("ATR: --")
            print("IB disconnected")
        
        atr = self.app.last_atr
        close = self.app.last_close
        high = self.app.last_high
        low = self.app.last_low
        try:
            atr_mult = float(self.atr_var.get())
        except ValueError:
            atr_mult = 0.0

        # Enable auto-update after 30 seconds from startup to avoid unrealistic updates from historical data
        if not self._allow_auto_update and (datetime.now() - self._startup_time).total_seconds() > 30:
            self._allow_auto_update = True

        if self._ib_connected and atr > 0 and close > 0:
            self.atr_display_var.set(f"Last close: {close:.2f}   ATR(14): {atr:.2f}   ATR x mult: {atr * atr_mult:.2f}")
            self.status_var.set("Live")
            
            # Check if high/low price hits TP/SL for any open positions
            hit_positions = self._check_tp_sl_hits(high, low)
            for position, result in hit_positions:
                self._auto_update_position_result(position, result)
        elif not self._ib_connected:
            # Keep showing disconnected status
            pass
        else:
            self.atr_display_var.set("ATR: --")
            self.status_var.set("Loading historical bars...")

        # Check browser status every 1 minute (120 iterations of 500ms)
        self._browser_check_counter += 1
        if self._browser_check_counter >= 120:
            self._browser_check_counter = 0
            if self.browser_connected and not self._check_browser_status():
                messagebox.showwarning("Browser Disconnected", "Browser has been closed. Please click 'Reconnect Browser' button to reconnect.")

        self.root.after(500, self._poll_status)

    def _bracket_distance_points(self, atr_mult: float) -> float:
        atr = self.app.last_atr
        if self.app.last_close <= 0:
            raise RuntimeError("No latest price available yet")
        if atr <= 0:
            raise RuntimeError("No ATR available yet")
        if atr_mult <= 0:
            raise ValueError("ATR Mult must be positive")
        min_tick = self.app.min_tick
        if min_tick is None or min_tick <= 0:
            raise RuntimeError("No tick size available yet")
        return round(atr * atr_mult) * min_tick

    def _ib_bracket_prices(self, action: str, distance_points: float) -> tuple[float, float]:
        last_close = self.app.last_close
        if action == "BUY":
            return last_close + distance_points, last_close - distance_points
        return last_close - distance_points, last_close + distance_points

    def _get_consecutive_losses_today(self) -> int:
        """Calculate consecutive loss trades for the current day from the trade record."""
        if not os.path.exists(self.trade_record_file):
            return 0
        
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            rows = list(reader)
        
        if not rows:
            return 0
        
        # Use shared function with today's date for live trading
        today = date.today().strftime('%Y-%m-%d')
        return calculate_consecutive_losses_today(rows, target_date=today)

    def _connect_browser(self) -> None:
        """Connect to browser (Firefox or Chrome) for tradovate.com/ninjatrader.com automation."""
        if not PYWINAUTO_AVAILABLE:
            messagebox.showwarning("Browser Automation", "pywinauto library is not installed. Cannot connect to browser.")
            return
        
        try:
            # Try Firefox first
            try:
                app = pywinauto.Application(backend="uia").connect(title_re=".*Firefox.*", timeout=2)
                browser = app.window(title_re=".*Firefox.*")
                self.browser_app = app
                self.browser_window = browser
                self.browser_connected = True
                self.browser_name = "Firefox"
                self._update_browser_button_state()
                print("Connected to Firefox browser")
                # Send test Ctrl+B automatically
                self._send_test_ctrl_b()
                messagebox.showinfo("Browser Connected", "Successfully connected to Firefox browser")
                self.root.focus_force()
                self.root.lift()
                return
            except:
                pass

            # Try Chrome if Firefox not found
            try:
                app = pywinauto.Application(backend="uia").connect(title_re=".*Chrome.*", timeout=2)
                browser = app.window(title_re=".*Chrome.*")
                self.browser_app = app
                self.browser_window = browser
                self.browser_connected = True
                self.browser_name = "Chrome"
                self._update_browser_button_state()
                print("Connected to Chrome browser")
                # Send test Ctrl+B automatically
                self._send_test_ctrl_b()
                messagebox.showinfo("Browser Connected", "Successfully connected to Chrome browser")
                self.root.focus_force()
                self.root.lift()
                return
            except:
                pass
            
            # Neither browser found
            self._disconnect_browser()
            messagebox.showwarning("Browser Not Found", "Could not find Chrome or Firefox browser. Please ensure browser is running.")
            self.root.focus_force()
            self.root.lift()
            
        except Exception as e:
            self._disconnect_browser()
            messagebox.showerror("Browser Connection Error", f"Error connecting to browser: {str(e)}")
            self.root.focus_force()
            self.root.lift()

    def _disconnect_browser(self) -> None:
        """Clear browser connection state and cached references."""
        self.browser_connected = False
        self.browser_app = None
        self.browser_window = None
        self.browser_name = ""
        self._cached_tradovate_tab = None
        self._update_browser_button_state()

    def _update_browser_button_state(self) -> None:
        """Update reconnect browser button state based on connection status."""
        if self.reconnect_browser_button is None:
            return
        
        if self.browser_connected:
            self.reconnect_browser_button.config(text="Tradovate/NinjaTrader Connected", state="disabled")
        else:
            self.reconnect_browser_button.config(text="Reconnect Browser", state="normal")

    def _check_browser_status(self) -> bool:
        """Check if browser is still connected and running."""
        if not self.browser_connected or self.browser_window is None:
            return False
        
        try:
            # Quick check if browser window still exists
            exists = self.browser_window.exists()
            if not exists:
                self._disconnect_browser()
            return exists
        except:
            self._disconnect_browser()
            return False

    def _find_tradovate_tab(self, browser) -> object | None:
        """Find the tradovate.com/ninjatrader.com tab in browser descendants."""
        start = time.time()
        for child in browser.descendants():
            window_text = child.window_text().lower()
            if (hasattr(child, 'window_text') and ('tradovate.com' in window_text or 'ninjatrader.com' in window_text)):
                print(f"find tradovate/ninjatrader tab time: {round(time.time() - start, 2)}")
                return child
        return None

    def _send_test_ctrl_b(self) -> None:
        """Send test Ctrl+B to tradovate.com/ninjatrader.com automatically."""
        try:
            browser = self.browser_window
            if browser is None:
                return
            
            tradovate_tab = self._find_tradovate_tab(browser)
            if tradovate_tab is None:
                return
            
            tradovate_tab.set_focus()
            time.sleep(random.random() * 0.2)
            send_keys("{ESC}")
            send_keys("^b")
            time.sleep(1)
            send_keys("^b")
            print("Test: Sent Ctrl+B to tradovate.com/ninjatrader.com")
        except Exception as e:
            print(f"Failed to send test Ctrl+B: {str(e)}")

    def _send_tradovate_shortcut(self, action: str, quantity_multiplier: int = 1, position_side: str = None, reverse_mode: bool = False) -> None:
        """Send keyboard shortcut to tradovate.com/ninjatrader.com browser tab.

        Args:
            action: "BUY", "SELL", or "CLOSE"
            quantity_multiplier: Number of times to send the shortcut (simulates order multiplier)
            position_side: For CLOSE action, the side of the position being closed ("BUY" or "SELL")
            reverse_mode: Whether reverse mode is enabled for this position
        """
        print(f"_send_tradovate_shortcut called: action={action}, quantity_multiplier={quantity_multiplier}, position_side={position_side}, reverse_mode={reverse_mode}")

        if not PYWINAUTO_AVAILABLE:
            messagebox.showwarning("Browser Automation", "pywinauto library is not installed. Cannot send keyboard shortcuts to tradovate.com/ninjatrader.com")
            return

        # Check if browser is still connected
        if not self._check_browser_status():
            messagebox.showwarning("Browser Disconnected", "Browser has been closed or is not connected. Please click 'Reconnect Browser' button.")
            return

        try:
            browser = self.browser_window
            if browser is None:
                messagebox.showwarning("Browser Not Connected", "Browser connection is not available. Please click 'Reconnect Browser' button.")
                return

            # Try to find the tab with tradovate.com/ninjatrader.com - use cached reference if available
            tradovate_tab = self._cached_tradovate_tab

            # If no cached tab or cached tab is invalid, search for it
            if tradovate_tab is None:
                tradovate_tab = self._find_tradovate_tab(browser)
                if tradovate_tab is None:
                    messagebox.showwarning("Tab Not Found", f"Could not find a tab with tradovate.com/ninjatrader.com in {self.browser_name}")
                    return
                self._cached_tradovate_tab = tradovate_tab

            # Set focus on the tradovate/NinjaTrader tab
            try:
                tradovate_tab.set_focus()
                time.sleep(random.random()*0.2)
                send_keys("{ESC}")
            except:
                # If cached tab is invalid, clear it and try to find again
                self._cached_tradovate_tab = None
                tradovate_tab = self._find_tradovate_tab(browser)
                if tradovate_tab is None:
                    messagebox.showwarning("Tab Not Found", f"Could not find a tab with tradovate.com/ninjatrader.com in {self.browser_name}")
                    return
                self._cached_tradovate_tab = tradovate_tab

                tradovate_tab.set_focus()
                time.sleep(random.random()*0.2)
                send_keys("{ESC}")

            # Determine which shortcut to send based on action
            if action == "CLOSE":
                if position_side is None:
                    # Get the side from the first open position
                    position_side = self._get_first_open_position_side()

                if position_side == "BUY":
                    # To close a BUY position, we need to SELL
                    close_action = "SELL"
                elif position_side == "SELL":
                    # To close a SELL position, we need to BUY
                    close_action = "BUY"
                else:
                    # Default to SELL if no position side found
                    close_action = "SELL"

                # Apply reverse mode if enabled
                if reverse_mode:
                    close_action = "SELL" if close_action == "BUY" else "BUY"

                shortcut = "^%b" if close_action == "BUY" else "^%s"
            else:
                # For BUY/SELL actions, use the action directly
                shortcut = "^%b" if action == "BUY" else "^%s"

            for _ in range(quantity_multiplier):
                send_keys(shortcut)
                time.sleep(random.random()*0.1)  # Small delay between key presses

        except Exception as e:
            messagebox.showwarning("Browser Automation Error", f"Could not send keyboard shortcut to tradovate.com/ninjatrader.com: {str(e)}")

    def _get_first_open_position_side(self) -> str:
        """Get the side of the first open position from the trade record."""
        if not os.path.exists(self.trade_record_file):
            return ""

        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                result = row.get('result', '').strip()
                if not result:
                    # This is an open position
                    return row.get('side', '').strip()

        return ""

    def _get_first_open_position_reverse_mode(self) -> bool:
        """Get the reverse_mode of the first open position from the trade record."""
        if not os.path.exists(self.trade_record_file):
            return False

        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                result = row.get('result', '').strip()
                if not result:
                    # This is an open position
                    # Check for both old and new field names for backward compatibility
                    reverse_str = row.get('reverse_mode', row.get('tradovate_reverse_mode', '0')).strip()
                    return reverse_str == "1"

        return False

    def _was_position_sent_to_tradovate(self) -> bool:
        """Check if the first open position was sent to Tradovate by checking its remark."""
        if not os.path.exists(self.trade_record_file):
            return False

        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                result = row.get('result', '').strip()
                if not result:
                    # This is an open position
                    remark = row.get('remark', '').strip()
                    return "Tradovate" in remark

        return False

    def _get_last_trade_result(self) -> str:
        """Get the result of the last closed trade from the trade record."""
        if not os.path.exists(self.trade_record_file):
            return ""
        
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            rows = list(reader)
            
            # Iterate from most recent to oldest
            for row in reversed(rows):
                result = row.get('result', '').strip()
                if result:
                    return result
        
        return ""

    def _send_order(self, action: str) -> None:
        try:
            symbol = self.symbol_var.get().strip()
            if not symbol:
                raise ValueError("Symbol is required")
            quantity = int(self.qty_var.get())
            atr_mult = float(self.atr_var.get())
            mt5_symbol = self.mt5_symbol_var.get().strip()
            mt5_contract_size = float(self.mt5_contract_size_var.get())
            distance_points = self._bracket_distance_points(atr_mult)
            
            # Use cached contract and min_tick if available, otherwise build and request
            if self._cached_contract is None or self._cached_min_tick is None:
                self.contract = build_contract(self.config, symbol)
                min_tick = self.app.request_contract_min_tick(2002, self.contract, self.config.timeout)
                self._cached_contract = self.contract
                self._cached_min_tick = min_tick
            else:
                self.contract = self._cached_contract
                min_tick = self._cached_min_tick
            
            # Determine trade decision using shared logic
            # Load all rows to determine decision
            rows = []
            if os.path.exists(self.trade_record_file):
                with open(self.trade_record_file, 'r', newline='') as f:
                    reader = csv.DictReader(f)
                    rows = list(reader)

            # Check if skip rules is enabled
            if self.skip_rules_var.get():
                # Skip all win-loss-counter rules, send same orders as demo with preset quantity
                is_trade = 1  # Always trade
                quantity_multiplier = 1  # Use preset quantity, no multiplier
                actual_action = action  # Use original action, no reversal
                reverse_reason = "SKIP-RULES"
                live_quantity = quantity  # Use preset quantity
            else:
                # Apply normal win-loss-counter rules
                # Use today's date for live trading decision
                today = date.today().strftime('%Y-%m-%d')
                is_trade, quantity_multiplier, reason = determine_trade_decision(rows, target_date=today)

                # Determine actual action based on is_trade state and reason
                if is_trade == 1:
                    # Follow trade: normal direction
                    actual_action = action
                    reverse_reason = "AUTO-CONSECUTIVE-LOSSES" if reason == "CONSECUTIVE-LOSSES" else ""
                elif is_trade == -1:
                    # Reverse trade: reverse direction
                    actual_action = "SELL" if action == "BUY" else "BUY"
                    reverse_reason = "AUTO-LAST-LOSS"
                else:
                    # No trade: no live orders
                    actual_action = action
                    reverse_reason = ""

                live_quantity = quantity * quantity_multiplier
            
            # Calculate TP/SL for demo trade (based on original action)
            demo_tp, demo_sl = self._ib_bracket_prices(action, distance_points)
            demo_tp = round(demo_tp / min_tick) * min_tick
            demo_sl = round(demo_sl / min_tick) * min_tick
            
            # Calculate TP/SL for live trading (based on actual action)
            live_tp, live_sl = self._ib_bracket_prices(actual_action, distance_points)
            live_tp = round(live_tp / min_tick) * min_tick
            live_sl = round(live_sl / min_tick) * min_tick
            
            status = []
            
            # Always record as demo trade
            demo_price = self.app.last_close
            self.demo_status_var.set(
                f"DEMO MODE - {action} {quantity} {symbol} | "
                f"Executed: {demo_price:.2f} | TP: {demo_tp:.2f} | SL: {demo_sl:.2f}"
            )
            status.append("DEMO MODE")
            
            # Send IB order only if checkbox is checked AND is_trade != 0
            if self.ib_send_var.get() and is_trade != 0:
                self.demo_status_var.set("")
                order_id = self.app.place_bracket_market_order(
                    self.contract,
                    actual_action,
                    live_quantity,
                    live_tp,
                    live_sl,
                )
                status.append(f"IB #{order_id}")
                if reverse_reason:
                    status[-1] += f" ({reverse_reason})"
                if quantity_multiplier > 1:
                    status[-1] += f" (2x QTY)"
            
            # Send MT5 order only if checkbox is checked AND is_trade != 0
            if self.mt5_send_var.get() and self.mt5_app.available and self.mt5_app.connected and is_trade != 0:
                mt5_order_id = self.mt5_app.place_bracket_market_order(
                    mt5_symbol or symbol,
                    actual_action,
                    float(quantity_multiplier),  # Use multiplier for MT5 volume
                    mt5_contract_size,
                    distance_points,
                    distance_points,
                )
                status.append(f"MT5 #{mt5_order_id} ({actual_action})")
                if reverse_reason:
                    status[-1] += f" ({reverse_reason})"
                if quantity_multiplier > 1:
                    status[-1] += f" (2x QTY)"
            
            # Send keyboard shortcut to tradovate.com/ninjatrader.com if checkbox is checked AND is_trade != 0
            if self.tradovate_send_var.get() and is_trade != 0:
                self._send_tradovate_shortcut(actual_action, quantity_multiplier)
                status.append(f"Tradovate ({actual_action})")
                if reverse_reason:
                    status[-1] += f" ({reverse_reason})"
                if quantity_multiplier > 1:
                    status[-1] += f" (2x QTY)"

            # Record trade once after all orders are sent
            remark = ", ".join(status)
            # Determine reverse_mode: True if actual_action differs from original action
            reverse = (actual_action != action)
            self._record_trade(
                ticker=symbol,
                open_price=self.app.last_close,
                take_profit=demo_tp,
                stoploss=demo_sl,
                quantity=1,  # Always use 1 for demo trade in Open Position
                side=action,
                demo_value="LIVE",
                remark=remark,
                reverse_mode=reverse
            )
                
            self.status_var.set(f"Sent {action} bracket order: " + ", ".join(status))
        except Exception as exc:
            messagebox.showerror("Order error", str(exc))

    def _close_all(self) -> None:
        try:
            symbol = self.symbol_var.get().strip()
            if not symbol:
                raise ValueError("Symbol is required")
            mt5_symbol = self.mt5_symbol_var.get().strip()
            self.contract = build_contract(self.config, symbol)
            
            status = []
            
            # Always record as demo trade
            self.demo_status_var.set(
                f"DEMO MODE - CLOSE {symbol}"
            )
            status.append("DEMO MODE")
            
            # Send IB close order only if checkbox is checked
            if self.ib_send_var.get():
                order_id = self.app.close_position(self.contract)
                status.append(f"IB #{order_id}")
            
            # Send MT5 close order only if checkbox is checked
            if self.mt5_send_var.get() and self.mt5_app.available and self.mt5_app.connected:
                mt5_order_id = self.mt5_app.close_position(mt5_symbol or symbol)
                status.append(f"MT5 #{mt5_order_id}")
            
            # Send keyboard shortcut to tradovate.com/ninjatrader.com if checkbox is checked AND position was sent to Tradovate
            if self.tradovate_send_var.get() and self._was_position_sent_to_tradovate():
                print(f"Tradovate send checkbox is checked and position was sent to Tradovate. Sending close shortcut...")
                reverse = self._get_first_open_position_reverse_mode()
                print(f"Reverse mode from history: {reverse}")
                self._send_tradovate_shortcut("CLOSE", quantity_multiplier=1, reverse_mode=reverse)
                status.append(f"Tradovate (CLOSE)")
                if reverse:
                    status[-1] += " (REVERSE)"
            else:
                if not self.tradovate_send_var.get():
                    print(f"Tradovate send checkbox is NOT checked. Skipping close shortcut.")
                elif not self._was_position_sent_to_tradovate():
                    print(f"Position was not sent to Tradovate. Skipping close shortcut.")
            
            # Update all open trades with result="CLOSE" and profit_loss=0
            self._update_all_open_positions_to_closed()
            
            self.status_var.set("Sent close-all order: " + ", ".join(status))
        except Exception as exc:
            messagebox.showerror("Close error", str(exc))

    def _update_all_open_positions_to_closed(self) -> None:
        """Update all open positions to have result='CLOSE' and profit_loss=0."""
        if not os.path.exists(self.trade_record_file):
            return
        
        # Read all rows from CSV
        rows = []
        updated_count = 0
        
        with open(self.trade_record_file, 'r', newline='') as f:
            reader = csv.DictReader(f)
            for row in reader:
                # Update all rows with empty result (open positions)
                if not row.get('result', '').strip():
                    row['result'] = "CLOSE"
                    row['profit_loss'] = 0
                    updated_count += 1
                rows.append(row)
        
        if updated_count == 0:
            return
        
        # Recalculate all derived fields
        rows = self._recalculate_derived_fields(rows)
        
        # Write updated rows back to CSV
        with open(self.trade_record_file, 'w', newline='') as f:
            writer = csv.DictWriter(f, fieldnames=self.trade_record_fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        
        # Refresh the table
        self._load_open_positions()
        
        # Update chart if window is open
        if self.chart_window is not None and tk.Toplevel.winfo_exists(self.chart_window):
            self.root.after(100, self._update_chart)
        
        # Update reverse order checkbox based on latest signal vs 5 SMA
        self._update_reverse_order_checkbox()
        
        print(f"Updated {updated_count} open position(s) to CLOSED")

    def _on_close(self) -> None:
        try:
            if self.app.isConnected():
                self.app.disconnect()
            self.mt5_app.shutdown()
        finally:
            self.root.quit()
            self.root.destroy()


def main() -> int:
    config = load_config()
    root = tk.Tk()
    TradingGUI(root, config)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

# create an auto re-connect mechanism - IBTWS