from contextlib import redirect_stdout
from datetime import datetime
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from openpyxl import Workbook
import pandas as pd

import GOLDMINI
import OILMINI
import NIFTYSupperBuy
import SENSEXSupperBuy
import scheduler


class SchedulerTradeSummaryTests(unittest.TestCase):
    def test_superbuy_negative_or_low_margin_falls_back_to_paper_quantity(self):
        contract = {
            "order_symbol": "TEST",
            "candle_symbol": "TEST-CANDLE",
        }
        for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
            with self.subTest(strategy=strategy.__name__):
                config = {
                    **strategy.CONFIG,
                    "lot_size": 20,
                    "allocation_per_trade": 35000,
                    "max_lots_per_trade": 5,
                }
                api = Mock()
                api.get_available_margin_details.return_value = {
                    "fno_margin_details": {"option_buying_power": -100.0}
                }
                with self.assertRaises(strategy.InsufficientMarginError):
                    strategy._place_live_buy(api, config, contract, 100.0)

                quantity = strategy._paper_buy_quantity(config, 100.0)
                self.assertEqual(quantity, 100)

                api.place_order.assert_not_called()

    def test_superbuy_margin_rejection_is_classified_for_paper_fallback(self):
        for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
            with self.subTest(strategy=strategy.__name__):
                error = RuntimeError("BUY rejected: insufficient available margin")
                self.assertTrue(strategy._is_insufficient_margin_error(error))
                self.assertFalse(
                    strategy._is_insufficient_margin_error(
                        RuntimeError("BUY rejected: symbol is invalid")
                    )
                )

    def test_daily_cap_switches_new_entries_to_paper_mode(self):
        config = {"enable_actual_trade": True}

        for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
            with self.subTest(strategy=strategy.__name__):
                self.assertFalse(strategy._is_paper_mode(config, False, None))
                self.assertTrue(
                    strategy._is_paper_mode(
                        config,
                        False,
                        "daily profit cap reached: P&L 6000.00 >= 6000.00",
                    )
                )
                self.assertTrue(strategy._is_paper_mode(config, True, None))

    def test_daily_cap_paper_mode_sends_one_email_and_says_real_orders_no(self):
        line = (
            "[DAILY LIMIT PAPER MODE] Script=NIFTYSupperBuy "
            "Time=2026-12-31T12:00:00 "
            "Reason=daily profit cap reached: P&L 6000.00 >= 6000.00 "
            "RealOrders=NO PaperTracking=YES"
        )
        scheduler.DAILY_LIMIT_EMAIL_GUARD.clear()
        with (
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {
                    "send_on_signals": True,
                    "signal_recipients": ["alerts@example.com"],
                },
            ),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            for strategy in ("NIFTYSupperBuy", "SENSEXSupperBuy"):
                strategy_line = line.replace("NIFTYSupperBuy", strategy)
                scheduler.process_daily_limit_paper_mode(
                    strategy, strategy_line, {"send_signal_emails": True}
                )
                scheduler.process_daily_limit_paper_mode(
                    strategy, strategy_line, {"send_signal_emails": True}
                )

        self.assertEqual(send_email.call_count, 2)
        for call, strategy in zip(
            send_email.call_args_list, ("NIFTYSupperBuy", "SENSEXSupperBuy")
        ):
            subject, body = call.args[:2]
            self.assertEqual(
                subject, f"[DAILY LIMIT] {strategy} switched to paper trading"
            )
            self.assertIn("Real orders: NO", body)
            self.assertIn("continue tracking signals and paper positions", body)
        self.assertEqual(
            send_email.call_args_list[0].kwargs["recipients"], ["alerts@example.com"]
        )

    def test_gold_fetches_two_minute_candles(self):
        api = Mock()
        api.EXCHANGE_MCX = "MCX"
        candle_frame = pd.DataFrame(
            {
                "date": pd.date_range(end=datetime.now(), periods=12, freq="min"),
                "close": [100.0] * 12,
            }
        )
        with (
            patch.dict(GOLDMINI.CONFIG, {"candle_interval": "2M"}),
            patch.object(GOLDMINI, "growwapi", api),
            patch.object(GOLDMINI, "_resolve_segment_constant", return_value="COM"),
            patch.object(GOLDMINI, "_get_cached_candles", return_value=(None, None)),
            patch.object(GOLDMINI, "_extract_candle_rows", return_value=[[]]),
            patch.object(GOLDMINI, "_build_dataframe", return_value=candle_frame),
            patch.object(GOLDMINI, "_set_cached_candles"),
        ):
            candles, error = GOLDMINI.fetch_recent_candles(
                "GOLDM-29Dec26-124000-CE", "SEGMENT_COMMODITY"
            )

        self.assertIsNone(error)
        self.assertEqual(len(candles), 12)
        self.assertEqual(
            api.get_historical_candles.call_args.kwargs["candle_interval"],
            "2minute",
        )

    def test_duplicate_email_send_is_suppressed_for_all_notifications(self):
        scheduler.EMAIL_SEND_GUARD.clear()
        with (
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {
                    "enabled": True,
                    "smtp_username": "gencinvestor@gmail.com",
                    "smtp_password": "test-password",
                    "from_email": "gencinvestor@gmail.com",
                    "to_emails": ["recipient@example.com", "RECIPIENT@example.com"],
                },
            ),
            patch.object(scheduler.smtplib, "SMTP_SSL") as smtp_ssl,
        ):
            smtp = smtp_ssl.return_value.__enter__.return_value
            first = scheduler.send_email_notification(
                "[PAPER TRADE] GOLD BUY", "body", high_priority=True
            )
            different = scheduler.send_email_notification(
                "[PAPER TRADE] GOLD BUY", "body with updated details"
            )
            duplicate = scheduler.send_email_notification(
                "[PAPER TRADE] GOLD BUY", "body"
            )

        self.assertTrue(first)
        self.assertTrue(different)
        self.assertFalse(duplicate)
        self.assertEqual(
            smtp.send_message.call_args_list[0].args[0]["To"],
            "recipient@example.com",
        )
        self.assertEqual(
            smtp.send_message.call_args_list[0].args[0]["X-Priority"],
            "1",
        )
        self.assertEqual(smtp.send_message.call_count, 2)

    def test_superbuy_manual_positions_are_not_auto_sold(self):
        for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
            with self.subTest(strategy=strategy.__name__):
                config = strategy.CONFIG
                order_symbol = (
                    f"{config['index_symbol']}{config['order_expiry'][0]}25150PE"
                )
                live_record = {
                    "order_symbol": order_symbol,
                    "qty": 130,
                    "entry_price": 51.22,
                }
                position = strategy._make_live_position(config, live_record)
                self.assertFalse(position["strategy_managed"])

                frame = pd.DataFrame(
                    {"close": [48.25], "date": ["2026-12-28T09:56:00"]}
                )
                api = Mock()
                with (
                    patch.object(strategy, "supertrend", return_value=(None, [-1])),
                    patch.object(strategy, "_log"),
                    patch.object(strategy, "_check_next_candle_warning", return_value=None),
                    patch.object(strategy, "_place_live_sell") as place_sell,
                ):
                    self.assertFalse(
                        strategy._monitor_position(api, config, position, frame, False)
                    )
                    target_frame = pd.DataFrame(
                        {
                            "close": [
                                position["entry_price"] + config["max_profit_points"]
                            ],
                            "date": ["2026-12-28T09:58:00"],
                        }
                    )
                    self.assertFalse(
                        strategy._monitor_position(
                            api, config, position, target_frame, False
                        )
                    )
                place_sell.assert_not_called()
                self.assertNotIn("exit_report", position)

                strategy._close_position_at_run_end(api, config, position, False)
                api.place_order.assert_not_called()

    def test_detected_manual_position_is_emailed_and_in_daily_summary(self):
        for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
            with self.subTest(strategy=strategy.__name__):
                config = strategy.CONFIG
                symbol = f"{config['index_symbol']}{config['order_expiry'][0]}25150PE"
                position = strategy._make_live_position(
                    config,
                    {"order_symbol": symbol, "qty": 130, "entry_price": 51.22},
                )
                detected_at = datetime(2026, 12, 28, 10, 0)

                with (
                    TemporaryDirectory() as temp_dir,
                    patch.object(strategy, "_now_ist", return_value=detected_at),
                    patch.object(strategy, "_log") as log,
                    patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)),
                    patch.object(scheduler, "MONTHLY_REPORT_DIR", Path(temp_dir) / "monthly"),
                    patch.dict(scheduler.TRADE_EVENT_EMAIL_GUARD, {}, clear=True),
                    patch.dict(
                        scheduler.CONFIG["email_notifications"],
                        {
                            "enabled": True,
                            "send_on_signals": True,
                            "send_daily_summary_on_stop": True,
                            "daily_summary_recipients": ["daily@example.com"],
                        },
                    ),
                    patch.object(scheduler, "send_email_notification") as send_email,
                ):
                    strategy._emit_manual_entry_signal(config, position)
                    signal = log.call_args.args[1]
                    scheduler.process_trade_signal(
                        config["script_name"].removesuffix(".py"),
                        signal,
                        {"send_signal_emails": True},
                    )
                    scheduler.email_daily_trade_summary(
                        {
                            "config_key": config["script_name"].removesuffix(".py"),
                            "started_at": detected_at,
                        },
                        "Trading window ended",
                    )

                self.assertIn("[TRADE SIGNAL]", signal)
                self.assertIn("Side=BUY", signal)
                self.assertIn("Price=51.22", signal)
                self.assertIn("Qty=130", signal)
                self.assertEqual(send_email.call_count, 2)
                self.assertIn("BUY", send_email.call_args.args[1])
                self.assertIn("51.22", send_email.call_args.args[1])
                self.assertEqual(
                    send_email.call_args.kwargs["recipients"], ["daily@example.com"]
                )

    def test_superbuy_max_profit_target_exits_strategy_positions(self):
        for strategy, target_points in (
            (NIFTYSupperBuy, 150),
            (SENSEXSupperBuy, 350),
        ):
            self.assertEqual(strategy.CONFIG["max_profit_points"], target_points)
            expected_milestone = 10 if strategy is NIFTYSupperBuy else 15
            self.assertEqual(
                strategy.CONFIG["milestone_points_by_side"],
                {"CE": expected_milestone, "PE": expected_milestone},
            )
            for live in (True, False):
                with self.subTest(strategy=strategy.__name__, live=live):
                    config = {**strategy.CONFIG, "enable_actual_trade": live}
                    entry_price = 50.0
                    position = {
                        "order_symbol": f"{config['index_symbol']}26D0125150CE",
                        "candle_symbol": f"{config['index_symbol']}-01Dec26-25150-CE",
                        "side": "CE",
                        "strike": 25150,
                        "qty": 1,
                        "entry_price": entry_price,
                        "entry_signal_candle_time": "2026-12-28T09:56:00",
                        "milestone_peak_price": entry_price,
                        "next_milestone": strategy._milestone_step(config, "CE"),
                        "next_drawdown_milestone": strategy._milestone_step(config, "CE"),
                        "strategy_managed": True,
                        "paper_only": False,
                    }
                    option_frame = pd.DataFrame(
                        {
                            "close": [entry_price, entry_price + target_points - 10],
                            "high": [entry_price, entry_price + target_points],
                            "date": [
                                "2026-12-28T09:56:00",
                                "2026-12-28T09:58:00",
                            ],
                        }
                    )
                    api = Mock()
                    with (
                        patch.object(strategy, "supertrend", return_value=(None, [1])),
                        patch.object(strategy, "_log"),
                        patch.object(
                            strategy, "_check_next_candle_warning", return_value=None
                        ),
                        patch.object(
                            strategy,
                            "_place_live_sell",
                            return_value=(entry_price + target_points, "target-order"),
                        ) as place_sell,
                        patch.object(strategy, "_save_live_state"),
                        patch.object(strategy, "_emit_trade_signal") as emit_signal,
                    ):
                        entry_candle = pd.DataFrame(
                            {
                                "close": [entry_price],
                                "high": [entry_price + target_points],
                                "date": ["2026-12-28T09:56:00"],
                            }
                        )
                        self.assertFalse(
                            strategy._monitor_position(
                                api, config, position, entry_candle, False
                            )
                        )
                        self.assertTrue(
                            strategy._monitor_position(
                                api, config, position, option_frame, False
                            )
                        )

                    if live:
                        place_sell.assert_called_once()
                    else:
                        place_sell.assert_not_called()
                    self.assertIn(
                        f"MAX_PROFIT: +{target_points} option points",
                        position["exit_report"]["reason"],
                    )
                    self.assertEqual(emit_signal.call_args.args[1], "SELL")
                    self.assertEqual(emit_signal.call_args.args[5], live)
                    self.assertIn("MAX_PROFIT", emit_signal.call_args.args[4])

    def test_sensex_stop_loss_exits_at_configured_option_point_drop(self):
        config = {**SENSEXSupperBuy.CONFIG, "enable_actual_trade": True}
        entry_price = 100.0
        position = {
            "order_symbol": "SENSEX27JAN25150CE",
            "candle_symbol": "SENSEX-28Jan27-25150-CE",
            "side": "CE",
            "strike": 25150,
            "qty": 20,
            "entry_price": entry_price,
            "entry_signal_candle_time": "2026-12-28T09:56:00",
            "milestone_peak_price": entry_price,
            "next_milestone": SENSEXSupperBuy._milestone_step(config, "CE"),
            "next_drawdown_milestone": SENSEXSupperBuy._milestone_step(config, "CE"),
            "strategy_managed": True,
            "paper_only": False,
        }
        option_frame = pd.DataFrame(
            {
                "close": [entry_price, entry_price - 45],
                "high": [entry_price, entry_price],
                "low": [entry_price, entry_price - 50],
                "date": ["2026-12-28T09:56:00", "2026-12-28T09:58:00"],
            }
        )

        with (
            patch.object(SENSEXSupperBuy, "supertrend", return_value=(None, [1])),
            patch.object(SENSEXSupperBuy, "_log"),
            patch.object(
                SENSEXSupperBuy, "_check_next_candle_warning", return_value=None
            ),
            patch.object(
                SENSEXSupperBuy,
                "_place_live_sell",
                return_value=(entry_price - 45, "stop-order"),
            ) as place_sell,
            patch.object(SENSEXSupperBuy, "_save_live_state"),
            patch.object(SENSEXSupperBuy, "_emit_trade_signal") as emit_signal,
        ):
            self.assertFalse(
                SENSEXSupperBuy._monitor_position(
                    Mock(),
                    config,
                    position,
                    option_frame.iloc[:1],
                    False,
                )
            )
            self.assertTrue(
                SENSEXSupperBuy._monitor_position(
                    Mock(), config, position, option_frame, False
                )
            )

        place_sell.assert_called_once()
        self.assertIn("STOP_LOSS: -50 option points", position["exit_report"]["reason"])
        self.assertEqual(emit_signal.call_args.args[1], "SELL")
        self.assertTrue(emit_signal.call_args.args[5])

    def test_superbuy_live_state_preserves_strategy_ownership(self):
        for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
            with self.subTest(strategy=strategy.__name__):
                config = strategy.CONFIG
                order_symbol = (
                    f"{config['index_symbol']}{config['order_expiry'][0]}25150PE"
                )
                position = strategy._make_live_position(
                    config,
                    {
                        "order_symbol": order_symbol,
                        "qty": 130,
                        "entry_price": 51.22,
                    },
                    {"order_symbol": order_symbol, "strategy_managed": True},
                )
                self.assertTrue(position["strategy_managed"])

    def test_superbuy_manual_exit_reconciliation_uses_supported_trade_page_size(self):
        api = Mock()
        api.SEGMENT_FNO = "FNO"
        api.get_order_list.return_value = {
            "orders": [
                {
                    "trading_symbol": "SENSEX26D2482400PE",
                    "transaction_type": "SELL",
                    "order_status": "EXECUTED",
                    "groww_order_id": "sell-order-1",
                    "order_date": "2026-12-24T10:16:00+05:30",
                }
            ]
        }
        api.get_trade_list_for_order.return_value = {
            "trades": [{"quantity": 80, "price": 183.0}]
        }
        position = {
            "order_symbol": "SENSEX26D2482400PE",
            "entry_time": "2026-12-24T10:05:00+05:30",
        }

        exit_price = SENSEXSupperBuy._manual_exit_fill(
            api,
            SENSEXSupperBuy.CONFIG,
            position,
            requested_quantity=80,
        )

        self.assertEqual(exit_price, 183.0)
        api.get_trade_list_for_order.assert_called_once_with(
            groww_order_id="sell-order-1",
            segment="FNO",
            page=0,
            page_size=50,
        )

    def test_merge_dict_recursively_applies_scheduler_overrides(self):
        config = {
            "email_notifications": {"enabled": False, "to_emails": []},
            "check_interval_seconds": 60,
        }

        result = scheduler._merge_dict(
            config,
            {
                "email_notifications": {"enabled": True},
                "check_interval_seconds": 30,
            },
        )

        self.assertIs(result, config)
        self.assertEqual(
            config,
            {
                "email_notifications": {"enabled": True, "to_emails": []},
                "check_interval_seconds": 30,
            },
        )

    def test_email_uses_hardcoded_sender_username(self):
        with (
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {
                    "enabled": True,
                    "smtp_username": "",
                    "smtp_password": "test-password",
                    "from_email": "",
                    "to_emails": ["recipient@example.com"],
                },
            ),
            patch.object(scheduler.smtplib, "SMTP_SSL") as smtp_ssl,
        ):
            smtp = smtp_ssl.return_value.__enter__.return_value
            sent = scheduler.send_email_notification("subject", "body")

        self.assertTrue(sent)
        smtp.login.assert_called_once_with(
            scheduler.DEFAULT_SMTP_USERNAME, "test-password"
        )
        self.assertEqual(
            smtp.send_message.call_args.args[0]["From"],
            scheduler.DEFAULT_SMTP_USERNAME,
        )

    def test_duplicate_email_send_is_suppressed(self):
        scheduler.EMAIL_SEND_GUARD.clear()
        with (
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {
                    "enabled": True,
                    "smtp_username": "gencinvestor@gmail.com",
                    "smtp_password": "test-password",
                    "from_email": "gencinvestor@gmail.com",
                    "to_emails": ["recipient@example.com"],
                },
            ),
            patch.object(scheduler.smtplib, "SMTP_SSL") as smtp_ssl,
        ):
            smtp = smtp_ssl.return_value.__enter__.return_value
            first = scheduler.send_email_notification("[DAILY SUMMARY] TEST 2026-12-07", "body")
            second = scheduler.send_email_notification("[DAILY SUMMARY] TEST 2026-12-07", "body")

        self.assertTrue(first)
        self.assertFalse(second)
        smtp.send_message.assert_called_once()

    def test_daily_summary_is_suppressed_when_body_changes_after_relaunch(self):
        scheduler.EMAIL_SEND_GUARD.clear()
        with (
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {
                    "enabled": True,
                    "smtp_username": "gencinvestor@gmail.com",
                    "smtp_password": "test-password",
                    "from_email": "gencinvestor@gmail.com",
                    "to_emails": ["recipient@example.com"],
                },
            ),
            patch.object(scheduler.smtplib, "SMTP_SSL") as smtp_ssl,
        ):
            smtp = smtp_ssl.return_value.__enter__.return_value
            first = scheduler.send_email_notification(
                "[DAILY SUMMARY] OILMINI 2026-12-15",
                "No trades",
            )
            second = scheduler.send_email_notification(
                "[DAILY SUMMARY] OILMINI 2026-12-15",
                "No trades; stop reason changed",
            )

        self.assertTrue(first)
        self.assertFalse(second)
        smtp.send_message.assert_called_once()

    def test_closed_position_does_not_block_a_new_entry(self):
        symbol = "CRUDEOILM-17Nov26-8000-CE"
        original_positions = OILMINI.positions
        try:
            OILMINI.positions = {
                symbol: {"status": "CLOSED"},
                "CRUDEOILM-17Nov26-8000-PE": {"status": "OPEN"},
            }

            self.assertIsNone(OILMINI.get_open_position(symbol))
            self.assertEqual(
                OILMINI.get_open_position("CRUDEOILM-17Nov26-8000-PE")["status"],
                "OPEN",
            )
        finally:
            OILMINI.positions = original_positions

    def test_oil_monitor_emits_ten_point_milestones_without_profit_target_exit(self):
        symbol = "CRUDEOILM-17Nov26-8000-PE"
        position = {
            "status": "OPEN",
            "entry_price": 60.0,
            "highest_price": 60.0,
            "qty": 10,
            "order_symbol": "CRUDEOILM17OCT8000PE",
            "side": "PE",
        }
        with (
            patch.object(OILMINI, "positions", {symbol: position}),
            patch.object(OILMINI, "debug_signal_positions", {}),
            patch.dict(
                OILMINI.CONFIG,
                {
                    "price_milestone_emails_enabled": True,
                    "price_milestone_points": 10.0,
                },
            ),
            patch.object(OILMINI, "fetch_latest_price_1m", return_value=90.0),
            patch.object(OILMINI, "place_sell_order") as sell,
        ):
            output = StringIO()
            with redirect_stdout(output):
                OILMINI.check_price_milestones()

        self.assertIn("Move=+10.00", output.getvalue())
        self.assertIn("Move=+20.00", output.getvalue())
        self.assertIn("Move=+30.00", output.getvalue())
        sell.assert_not_called()

    def test_gold_sell_removes_symbol_from_milestone_tracking(self):
        symbol = "GOLDM-29Dec26-124000-PE"
        position = {
            "status": "OPEN",
            "entry_price": 254.50,
            "highest_price": 254.50,
            "qty": 10,
            "order_symbol": "GOLDM_ORDER",
            "side": "PE",
            "strike": 124000,
        }
        with (
            patch.object(GOLDMINI, "positions", {symbol: position}),
            patch.object(GOLDMINI, "debug_signal_positions", {symbol: dict(position)}),
            patch.dict(GOLDMINI.exit_attempt_tracker, {}, clear=True),
            patch.dict(GOLDMINI.pullback_reentry_tracker, {}, clear=True),
            patch.dict(GOLDMINI.side_cooldown_tracker, {"CE": 0, "PE": 0}),
            patch.dict(GOLDMINI.candle_to_side, {symbol: "PE"}),
            patch.dict(
                GOLDMINI.CONFIG,
                {
                    "enable_actual_trade": False,
                    "exit_order_cooldown_sec": 0,
                    "pullback_reentry_enabled": False,
                },
            ),
        ):
            GOLDMINI.place_sell_order(symbol, "GOLDM_ORDER", 750.0, reason="DIRECTION_CHANGE")
            self.assertNotIn(symbol, GOLDMINI.debug_signal_positions)

    def test_commodity_price_move_subject_is_compact(self):
        line = (
            "[PRICE MILESTONE] Script=GOLDMINI Time=2026-12-23T16:00:00 "
            "Symbol=GOLDM-29Dec26-50000-CE Side=CE Strike=50000 "
            "Entry=100.00 Price=200.00 Qty=1 OrderPlaced=NO "
            "Move=+100.00 Direction=UP"
        )
        with (
            patch.dict(scheduler.CONFIG["email_notifications"], {"send_on_signals": True}),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_price_milestone(
                "GOLDMINI", line, script_config={"send_signal_emails": True}
            )

        self.assertEqual(
            send_email.call_args.args[0],
            "GOLD CE 50000 Moved (+100)",
        )

    def test_paper_trade_buy_and_sell_update_position_without_broker(self):
        symbol = "CRUDEOILM-17Nov26-8000-CE"
        order_symbol = "CRUDEOILM17OCT8000CE"
        with (
            patch.object(OILMINI, "positions", {}),
            patch.dict(OILMINI.candle_to_side, {symbol: "CE"}),
            patch.dict(OILMINI.side_cooldown_tracker, {"CE": 0, "PE": 0}),
            patch.dict(OILMINI.exit_attempt_tracker, {}),
            patch.dict(OILMINI.pullback_reentry_tracker, {}),
            patch.object(OILMINI, "trades_today_ce", 0),
            patch.object(OILMINI, "trades_today_pe", 0),
            patch.dict(
                OILMINI.CONFIG,
                {
                    "enable_actual_trade": False,
                    "lot_size": 10,
                    "max_lots_per_trade": 1,
                    "allocation_per_trade": 1000,
                    "pullback_reentry_enabled": False,
                },
            ),
            patch.object(OILMINI, "place_order_with_retry") as broker_order,
        ):
            OILMINI.place_buy_order(symbol, order_symbol, 50.0, 50.0, strike=8000)
            self.assertEqual(OILMINI.positions[symbol]["status"], "OPEN")
            OILMINI.place_sell_order(symbol, order_symbol, 80.0, reason="MAX_PROFIT: +30 pts")

            self.assertEqual(OILMINI.positions[symbol]["status"], "CLOSED")
            self.assertEqual(OILMINI.positions[symbol]["qty"], 0)
            broker_order.assert_not_called()

    def test_summary_shows_option_side_action_and_sell_peak(self):
        rows = [
            {
                "Script": "OILMINI",
                "Side": "BUY",
                "Symbol": "CRUDEOILM-17Nov26-8000-CE",
                "Time": "2026-11-17T15:57:02",
                "Strike": 8000,
                "Price": 60.35,
                "Reason": "Supertrend flip entry",
                "Order Placed": "NO",
                "Highest Price Observed": "",
            },
            {
                "Script": "OILMINI",
                "Side": "SELL",
                "Symbol": "CRUDEOILM-17Nov26-8000-CE",
                "Time": "2026-11-17T16:09:04",
                "Strike": 8000,
                "Price": 90.35,
                "Reason": "MAX_PROFIT: +30 pts",
                "Order Placed": "NO",
                "Highest Price Observed": 92.4,
            },
        ]

        text_rows = scheduler._trade_rows_text(
            rows, columns=scheduler.DAILY_SUMMARY_COLUMNS
        ).splitlines()
        legacy_rows = scheduler._trade_rows_text(rows).splitlines()

        self.assertIn("Side (CE/PE)", text_rows[0])
        self.assertIn("Action", text_rows[0])
        self.assertIn("CE | BUY", text_rows[1])
        self.assertIn("CE | SELL", text_rows[2])
        self.assertTrue(text_rows[1].endswith("NO | "))
        self.assertTrue(text_rows[2].endswith("NO | 92.4"))
        self.assertIn("Script", legacy_rows[0])
        self.assertIn("2026-11-17T15:57:02", legacy_rows[1])

    def test_daily_summary_uses_compact_table_and_shows_today_pnl(self):
        signals = [
            (
                "[TRADE SIGNAL] Script=SENSEXINTRA Side=BUY "
                "Time=2026-11-18T09:59:03 Symbol=SENSEX-19Nov26-82300-CE "
                "Strike=82300 Price=361.00 Qty=80 Reason=Supertrend flip entry OrderPlaced=NO"
            ),
            (
                "[TRADE SIGNAL] Script=SENSEXINTRA Side=SELL "
                "Time=2026-11-18T10:30:09 Symbol=SENSEX-19Nov26-82300-CE "
                "Strike=82300 Price=500.00 Qty=80 Reason=TSL OrderPlaced=NO HighestPrice=520"
            ),
        ]

        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)),
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {
                        "enabled": True,
                        "send_daily_summary_on_stop": True,
                        "daily_summary_recipients": ["test@example.com"],
                    },
                ),
                patch.dict(
                    scheduler.SCRIPTS_SCHEDULE,
                    {"SENSEXINTRA": {"send_daily_summary_on_stop": True}},
                ),
                patch.object(scheduler, "send_email_notification") as send_email,
            ):
                for signal in signals:
                    scheduler.append_trade_to_report(
                        "SENSEXINTRA", scheduler.parse_trade_signal(signal)
                    )

                scheduler.email_daily_trade_summary(
                    {
                        "config_key": "SENSEXINTRA",
                        "started_at": datetime(2026, 11, 18, 9, 30),
                    },
                    "Strategy completed normally",
                )

        body = send_email.call_args.args[1]
        self.assertIn("Today PNL: 11120.00", body)
        self.assertIn(
            "Side (CE/PE) | Action | Time | Strike | Price | Reason | Qty | "
            "PnL | Order Placed | Highest Price Observed",
            body,
        )
        self.assertIn("CE | BUY | 09:59:03 | 82300", body)
        self.assertIn("CE | SELL | 10:30:09 | 82300 | 500", body)
        self.assertNotIn("Price milestones", body)
        self.assertIn("<strong>Today PNL:</strong> 11120.00", send_email.call_args.kwargs["html_body"])

    def test_320trade_keeps_its_previous_daily_summary_format(self):
        script_names = ("320TRADE",)

        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)),
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {
                        "enabled": True,
                        "send_daily_summary_on_stop": True,
                        "daily_summary_recipients": ["test@example.com"],
                    },
                ),
                patch.dict(
                    scheduler.SCRIPTS_SCHEDULE,
                    {
                        name: {"send_daily_summary_on_stop": True}
                        for name in script_names
                    },
                ),
                patch.object(scheduler, "send_email_notification") as send_email,
            ):
                for name in script_names:
                    scheduler.email_daily_trade_summary(
                        {
                            "config_key": name,
                            "started_at": datetime(2026, 11, 18, 9, 30),
                        },
                        "Strategy completed normally",
                    )

        self.assertEqual(send_email.call_count, len(script_names))
        for call, name in zip(send_email.call_args_list, script_names):
            body = call.args[1]
            self.assertIn(f"{name} completed", body)
            self.assertIn("No completed live or paper CE/PE trade outcomes were recorded.", body)
            self.assertNotIn("Today PNL:", body)

    def test_commodity_daily_summary_includes_pnl_table_without_attachment(self):
        buy_signal = (
            "[TRADE SIGNAL] Script=OILMINI Side=BUY Time=2026-11-18T16:00:00 "
            "Symbol=CRUDEOILM-19Nov26-8000-CE Strike=8000 Price=50.00 "
            "Qty=10 Reason=entry OrderPlaced=NO"
        )
        sell_signal = (
            "[TRADE SIGNAL] Script=OILMINI Side=SELL Time=2026-11-18T16:10:00 "
            "Symbol=CRUDEOILM-19Nov26-8000-CE Strike=8000 Price=80.00 "
            "Reason=exit OrderPlaced=NO"
        )
        result = (
            "[TRADE RESULT] Script=OILMINI Side=SELL Time=2026-11-18T16:10:00 "
            "Symbol=CRUDEOILM-19Nov26-8000-CE Strike=8000 BuyAt=50.00 "
            "SellAt=80.00 Qty=10 PnL=300 OrderPlaced=NO"
        )

        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)),
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {
                        "enabled": True,
                        "send_daily_summary_on_stop": True,
                        "daily_summary_recipients": ["daily@example.com"],
                    },
                ),
                patch.object(scheduler, "send_email_notification") as send_email,
            ):
                for line in (buy_signal, sell_signal):
                    scheduler.process_trade_signal("OILMINI", line)
                scheduler.process_trade_result("OILMINI", result)
                scheduler.email_daily_trade_summary(
                    {
                        "config_key": "OILMINI",
                        "started_at": datetime(2026, 11, 18, 15, 30),
                    },
                    "Trading window ended",
                )

            body = send_email.call_args.args[1]
            self.assertIn("Today PNL: 300.00", body)
            self.assertIn("Qty | PnL | Order Placed", body)
            self.assertIn("CE | SELL | 16:10:00 | 8000 | 80.00 | exit | 10 | 300.00", body)
            self.assertIn("<td>300.00</td>", send_email.call_args.kwargs["html_body"])
            self.assertEqual(send_email.call_args.kwargs["recipients"], ["daily@example.com"])
            self.assertIsNone(send_email.call_args.kwargs.get("attachment_path"))

    def test_superbuy_daily_summary_includes_completed_trade_pnl(self):
        signals = [
            (
                "[TRADE SIGNAL] Script=SENSEXSupperBuy Side=BUY "
                "Time=2026-11-18T09:59:03 Symbol=SENSEX-19Nov26-82300-CE "
                "Strike=82300 Price=361.00 Qty=80 Reason=entry OrderPlaced=NO"
            ),
            (
                "[TRADE SIGNAL] Script=SENSEXSupperBuy Side=SELL "
                "Time=2026-11-18T10:30:09 Symbol=SENSEX-19Nov26-82300-CE "
                "Strike=82300 Price=500.00 Qty=80 PnL=11120 "
                "Reason=exit OrderPlaced=NO"
            ),
        ]

        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)),
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {
                        "enabled": True,
                        "send_daily_summary_on_stop": True,
                        "daily_summary_recipients": ["daily@example.com"],
                    },
                ),
                patch.object(scheduler, "send_email_notification") as send_email,
            ):
                for signal in signals:
                    scheduler.append_trade_to_report(
                        "SENSEXSupperBuy", scheduler.parse_trade_signal(signal)
                    )
                scheduler.email_daily_trade_summary(
                    {
                        "config_key": "SENSEXSupperBuy",
                        "started_at": datetime(2026, 11, 18, 9, 15),
                    },
                    "Script completed normally",
                )

        body = send_email.call_args.args[1]
        self.assertIn("Today PNL: 11120.00", body)
        self.assertIn("CE | SELL | 10:30:09 | 82300 | 500.00", body)
        self.assertIn("11120.00 | NO", body)
        self.assertIn("11120.00", send_email.call_args.kwargs["html_body"])
        self.assertNotIn("Excel report:", body)
        self.assertIsNone(send_email.call_args.kwargs.get("attachment_path"))

    def test_completed_trade_result_does_not_duplicate_a_pnl_sell_signal(self):
        symbol = "NATGASMINI-19Nov26-800-CE"
        timestamp = scheduler.get_ist_time().isoformat(timespec="seconds")
        sell_signal = (
            f"[TRADE SIGNAL] Script=NATGASMINI Side=SELL Time={timestamp} "
            f"Symbol={symbol} Strike=800 Price=80 Qty=10 PnL=300 "
            "Reason=exit OrderPlaced=NO"
        )
        result = (
            "[TRADE RESULT] Script=NATGASMINI Side=SELL "
            f"Symbol={symbol} Strike=800 BuyAt=50 SellAt=80 PnL=300"
        )

        with TemporaryDirectory() as temp_dir:
            with patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)):
                scheduler.append_trade_to_report(
                    "NATGASMINI", scheduler.parse_trade_signal(sell_signal)
                )
                scheduler.process_trade_result("NATGASMINI", result)

            trade_date = datetime.fromisoformat(timestamp).strftime("%Y%m%d")
            report_path = Path(temp_dir) / f"trades_NATGASMINI_{trade_date}.xlsx"
            rows = scheduler._trade_report_rows(report_path)

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["PnL"], 300)

    def test_index_sell_result_does_not_send_a_second_email(self):
        for script_name, symbol, strike in (
            ("NIFTYIntra", "NIFTY-29Dec26-25000-CE", "25000"),
            ("SENSEXINTRA", "SENSEX-31Dec26-82000-PE", "82000"),
        ):
            with self.subTest(script_name=script_name):
                signal = (
                    f"[TRADE SIGNAL] Script={script_name} Side=SELL "
                    f"Time=2026-12-29T15:30:00 Symbol={symbol} "
                    f"Strike={strike} Price=80.00 SellAt=80.00 PnL=300 "
                    "Reason=exit OrderPlaced=NO"
                )
                result = (
                    f"[TRADE RESULT] Script={script_name} Side=SELL "
                    f"Symbol={symbol} Strike={strike} BuyAt=50.00 "
                    "SellAt=80.00 PnL=300"
                )
                with (
                    patch.dict(scheduler.TRADE_EVENT_EMAIL_GUARD, {}, clear=True),
                    patch.dict(
                        scheduler.CONFIG["email_notifications"],
                        {"send_on_signals": True},
                    ),
                    patch.object(scheduler, "get_ist_time", return_value=datetime(2026, 12, 29, 15, 30, 3)),
                    patch.object(
                        scheduler,
                        "append_trade_to_report",
                        return_value=(Path("trades.xlsx"), True),
                    ),
                    patch.object(scheduler, "append_trade_to_monthly_report"),
                    patch.object(scheduler, "send_email_notification") as send_email,
                ):
                    scheduler.process_trade_signal(
                        script_name, signal, {"send_signal_emails": True}
                    )
                    scheduler.process_trade_result(
                        script_name, result, {"send_signal_emails": True}
                    )

                send_email.assert_called_once()

    def test_buy_signal_after_order_confirmation_sends_one_email(self):
        confirmation = (
            "[2026-12-29 10:00:01] [PAPER BUY TRACKED] "
            "NIFTY-29Dec26-25000-CE Qty=50 Price=80.00"
        )
        signal = (
            "[TRADE SIGNAL] Script=NIFTYIntra Side=BUY "
            "Time=2026-12-29T15:30:02 Symbol=NIFTY-29Dec26-25000-CE "
            "Strike=25000 Price=80.00 Qty=50 Reason=entry OrderPlaced=NO"
        )
        with (
            patch.dict(scheduler.TRADE_EVENT_EMAIL_GUARD, {}, clear=True),
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {"send_on_signals": True},
            ),
            patch.object(
                scheduler,
                "append_trade_to_report",
                return_value=(Path("trades.xlsx"), True),
            ),
            patch.object(scheduler, "append_trade_to_monthly_report"),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_order_confirmation(
                "NIFTYIntra", confirmation, {"send_signal_emails": True}
            )
            scheduler.process_trade_signal(
                "NIFTYIntra", signal, {"send_signal_emails": True}
            )

        send_email.assert_called_once()

    def test_clean_script_exit_sends_normal_completion_summary(self):
        process = Mock()
        process.poll.return_value = 0
        process.returncode = 0
        run_context = {"config_key": "NIFTYIntra", "process": process}
        running_processes = {"NIFTYIntra": run_context}
        launch_logged = {"NIFTYIntra"}

        with (
            patch.object(scheduler, "stop_script") as stop_script,
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.handle_process_state_changes(
                running_processes, launch_logged, {}
            )

        stop_script.assert_called_once_with(
            run_context,
            scheduler.SCRIPTS_SCHEDULE["NIFTYIntra"],
            reason="Script completed normally",
            terminate_process=False,
        )
        self.assertEqual(running_processes, {})
        self.assertEqual(launch_logged, set())
        send_email.assert_not_called()

    def test_auth_failure_exit_zero_is_blocked_without_daily_summary(self):
        process = Mock()
        process.poll.return_value = 0
        process.returncode = 0
        run_context = {
            "config_key": "OILMINI",
            "process": process,
            "recent_output": [
                "[ERROR] Authentication failed: The rate limit for the Groww API has been exceeded.",
                "[INFO] Script loaded in safe mode.",
            ],
        }
        running_processes = {"OILMINI": run_context}
        launch_logged = {"OILMINI"}
        blocked_failures = {}

        with (
            patch.object(scheduler, "stop_script") as stop_script,
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.handle_process_state_changes(
                running_processes, launch_logged, blocked_failures
            )

        stop_script.assert_called_once_with(
            run_context,
            scheduler.SCRIPTS_SCHEDULE["OILMINI"],
            reason="Process exited unexpectedly",
            terminate_process=False,
        )
        self.assertIn("OILMINI", blocked_failures)
        self.assertEqual(running_processes, {})
        self.assertEqual(launch_logged, set())
        crash_email = send_email.call_args
        self.assertTrue(crash_email.args[0].startswith("[SCRIPT CRASH]"))

    def test_non_yahoo_scan_email_is_skipped_when_no_buy_signals_exist(self):
        output = (
            "[SCAN RESULTS] Script=SupperDayScan Period=daily ScanDate=2026-12-18 "
            'Results=[{"symbol":"ABC","side":"SELL","date":"2026-12-17","price":90,"supertrend":95}]'
        )

        with patch.object(scheduler, "send_email_notification") as send_email:
            scheduler.process_scan_results(
                "SupperDayScan",
                output,
                script_config={"send_signal_emails": True},
            )

        send_email.assert_not_called()

    def test_scanner_stop_does_not_send_generic_daily_summary(self):
        run_context = {
            "config_key": "yfday",
            "started_at": datetime(2026, 12, 18, 22, 0),
            "daily_summary_email_sent": False,
        }

        with patch.object(scheduler, "send_email_notification") as send_email:
            scheduler.email_daily_trade_summary(
                run_context,
                "Scanner completed normally",
                {"send_daily_summary_on_stop": False},
            )

        send_email.assert_not_called()
        self.assertFalse(run_context["daily_summary_email_sent"])

    def test_non_yahoo_scan_emails_attach_formatted_excel_reports(self):
        scan_date = "2026-11-19"
        results = [
            {
                "symbol": "ABC",
                "side": "BUY",
                "date": "2026-11-18",
                "price": 100.5,
                "supertrend": 98.0,
            },
            {
                "symbol": "XYZ",
                "side": "SELL",
                "date": "2026-11-18",
                "price": 90.0,
                "supertrend": 95.0,
            },
        ]

        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)),
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {"enabled": True, "send_on_signals": True},
                ),
                patch.object(scheduler, "send_email_notification") as send_email,
            ):
                for period, script_name in (("weekly", "SupperWeekScan"),):
                    output = (
                        f"[SCAN RESULTS] Script={script_name} Period={period} "
                        f"ScanDate={scan_date} Results="
                        f"{json.dumps(results, separators=(',', ':'))}"
                    )
                    scheduler.process_scan_results(
                        script_name, output, script_config={"send_signal_emails": True}
                    )

            self.assertEqual(send_email.call_count, 1)
            for call, period in zip(send_email.call_args_list, ("weekly",)):
                body = call.args[1]
                self.assertIn("BUY signals (1)", body)
                self.assertIn("ABC", body)
                self.assertNotIn("SELL | XYZ", body)
                self.assertNotIn("XYZ", body)
                self.assertIn("ABC", call.kwargs["html_body"])
                self.assertNotIn("XYZ", call.kwargs["html_body"])
                attachment_path = call.kwargs["attachment_path"]
                self.assertTrue(attachment_path.exists())
                self.assertEqual(attachment_path.name, f"{period}_scan_20261119.xlsx")
                workbook = scheduler.load_workbook(
                    attachment_path, read_only=True, data_only=True
                )
                try:
                    sheet = workbook["Scan Results"]
                    self.assertEqual(
                        tuple(cell.value for cell in sheet[1]),
                        ("Stock Name", "Price", "ST Value", "Signal", "Generated Date"),
                    )
                    self.assertEqual(
                        tuple(cell.value for cell in sheet[2][:4]),
                        ("ABC", 100.5, 98.0, "BUY"),
                    )
                    self.assertIsNone(sheet.cell(row=3, column=1).value)
                    self.assertEqual(
                        sheet.cell(row=2, column=5).value.strftime("%Y-%m-%d"),
                        "2026-11-18",
                    )
                    self.assertEqual(
                        sheet.cell(row=2, column=5).number_format,
                        "yyyy-mm-dd",
                    )
                finally:
                    workbook.close()

    def test_yahoo_scanners_email_sell_only_daily_and_weekly_results(self):
        signals = [
            {
                "symbol": "XYZ",
                "side": "SELL",
                "date": "2026-11-18",
                "price": 90.0,
                "supertrend": 95.0,
            },
        ]

        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "RUN_LOG_DIR", Path(temp_dir)),
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {"scan_report_recipients": ["gencinvestor@example.com"]},
                ),
                patch.object(scheduler, "send_email_notification") as send_email,
            ):
                for script_name, period in (("yfday", "daily"), ("yfweek", "weekly")):
                    output = (
                        f"[SCAN RESULTS] Script={script_name} Period={period} "
                        f"ScanDate=2026-11-19 "
                        f"Results={json.dumps(signals, separators=(',', ':'))}"
                    )
                    scheduler.process_scan_results(
                        script_name, output, script_config={"send_signal_emails": True}
                    )

            self.assertEqual(send_email.call_count, 2)
            for call in send_email.call_args_list:
                self.assertIn("Signals (1)", call.args[1])
                self.assertIn("SELL | XYZ", call.args[1])
                self.assertIn("XYZ", call.kwargs["html_body"])
                self.assertEqual(
                    call.kwargs["recipients"], ["gencinvestor@example.com"]
                )
                workbook = scheduler.load_workbook(
                    call.kwargs["attachment_path"], read_only=True, data_only=True
                )
                try:
                    sheet = workbook["Scan Results"]
                    self.assertEqual(
                        tuple(cell.value for cell in sheet[2][:4]),
                        ("XYZ", 90.0, 95.0, "SELL"),
                    )
                finally:
                    workbook.close()

    def test_yahoo_scanner_schedules(self):
        config_data = json.loads(scheduler.CONFIG_FILE.read_text(encoding="utf-8"))

        self.assertFalse(config_data["scripts"]["yfday"]["enabled"])
        self.assertEqual(config_data["scripts"]["yfday"]["run_time_start"], "20:00")
        self.assertEqual(config_data["scripts"]["yfday"]["run_time_end"], "21:00")
        self.assertTrue(config_data["scripts"]["yfday"]["send_signal_emails"])
        self.assertFalse(config_data["scripts"]["yfweek"]["enabled"])
        self.assertEqual(config_data["scripts"]["yfweek"]["run_days"], ["FRIDAY"])
        self.assertEqual(config_data["scripts"]["yfweek"]["run_time_start"], "20:00")
        self.assertEqual(config_data["scripts"]["yfweek"]["run_time_end"], "20:30")
        self.assertTrue(config_data["scripts"]["yfweek"]["send_signal_emails"])

    def test_sell_highest_price_is_parsed(self):
        signal = (
            "[TRADE SIGNAL] Script=OILMINI Side=SELL "
            "Time=2026-11-17T16:09:04 Symbol=CRUDEOILM-17Nov26-8000-CE "
            "Strike=8000 Price=90.35 Reason=MAX_PROFIT: +30 pts "
            "OrderPlaced=NO HighestPrice=92.40"
        )

        trade = scheduler.parse_trade_signal(signal)

        self.assertEqual(trade["Highest Price Observed"], "92.40")
        self.assertEqual(
            scheduler._trade_report_values(trade)[
                scheduler.TRADE_REPORT_COLUMNS.index("Highest Price")
            ],
            92.4,
        )

    def test_ten_point_milestone_requests_an_email(self):
        line = (
            "[PRICE MILESTONE] Script=OILMINI Time=2026-11-17T16:00:00 "
            "Symbol=CRUDEOILM-17Nov26-8000-CE Side=CE Strike=8000 "
            "Entry=60.00 Price=70.00 Qty=10 OrderPlaced=NO "
            "Move=+10.00 Direction=UP"
        )
        with (
            patch.dict(scheduler.CONFIG["email_notifications"], {"send_on_signals": True}),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_price_milestone(
                "OILMINI", line, script_config={"send_signal_emails": True}
            )

        send_email.assert_called_once()
        subject, body = send_email.call_args.args[:2]
        self.assertEqual(subject, "OIL CE 8000 Moved (+10)")
        self.assertIn("Side: CE", body)
        self.assertIn("Strike: 8000", body)
        self.assertIn("Quantity: 10", body)
        self.assertIn("Real order: No", body)
        html_body = send_email.call_args.kwargs["html_body"]
        self.assertIn(
            '<strong style="color: #16803c;">+10.00 points</strong>',
            html_body,
        )
        self.assertIn("<td>70.00</td>", html_body)
        self.assertNotIn("<strong>70.00</strong>", html_body)

    def test_milestone_email_highlights_positive_and_negative_point_moves(self):
        base = {
            "Script": "NIFTYSupperBuy",
            "Time": "2026-12-11T09:34:00",
            "Side": "CE",
            "Strike": "26000",
            "Entry": "100.00",
            "Price": "115.00",
            "Qty": "65",
            "Order Placed": "NO",
        }

        _, positive_html = scheduler._build_price_milestone_content(
            {**base, "Move": "+15", "Direction": "UP"}
        )
        _, negative_html = scheduler._build_price_milestone_content(
            {**base, "Move": "-15", "Direction": "DOWN"}
        )

        self.assertIn(
            '<strong style="color: #16803c;">+15.00 points</strong>',
            positive_html,
        )
        self.assertIn(
            '<strong style="color: #c62828;">-15.00 points</strong>',
            negative_html,
        )

    def test_next_option_candle_warning_checks_only_the_first_closed_candle(self):
        signal_time = pd.Timestamp("2026-12-11 09:30:00")
        frame = pd.DataFrame(
            [
                {"date": signal_time, "open": 100.0, "close": 105.0},
                {"date": signal_time + pd.Timedelta(minutes=2), "open": 105.0, "close": 102.0},
                {"date": signal_time + pd.Timedelta(minutes=4), "open": 102.0, "close": 99.0},
            ]
        )
        position = {
            "entry_signal_candle_time": str(signal_time),
            "next_candle_warning_checked": False,
        }

        for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
            with self.subTest(strategy=strategy.__name__):
                position_copy = dict(position)
                self.assertIsNone(
                    strategy._check_next_candle_warning(
                        position_copy, frame.iloc[:1]
                    )
                )
                self.assertFalse(position_copy["next_candle_warning_checked"])

                warning = strategy._check_next_candle_warning(position_copy, frame)

                self.assertEqual(
                    warning,
                    {
                        "time": (
                            signal_time + pd.Timedelta(minutes=2)
                        ).isoformat(),
                        "open": 105.0,
                        "close": 102.0,
                    },
                )
                self.assertTrue(position_copy["next_candle_warning_checked"])
                self.assertIsNone(
                    strategy._check_next_candle_warning(position_copy, frame)
                )

    def test_next_option_candle_warning_is_suppressed_for_green_and_doji(self):
        signal_time = pd.Timestamp("2026-12-11 09:30:00")
        for close in (106.0, 105.0):
            frame = pd.DataFrame(
                [
                    {"date": signal_time, "open": 100.0, "close": 105.0},
                    {
                        "date": signal_time + pd.Timedelta(minutes=2),
                        "open": 105.0,
                        "close": close,
                    },
                ]
            )
            for strategy in (NIFTYSupperBuy, SENSEXSupperBuy):
                with self.subTest(strategy=strategy.__name__, close=close):
                    position = {
                        "entry_signal_candle_time": str(signal_time),
                        "next_candle_warning_checked": False,
                    }

                    self.assertIsNone(
                        strategy._check_next_candle_warning(position, frame)
                    )
                    self.assertTrue(position["next_candle_warning_checked"])

    def test_next_candle_warning_sends_one_red_warning_email(self):
        line = (
            "[NEXT CANDLE WARNING] Script=NIFTYSupperBuy "
            "Time=2026-12-11T09:32:00 Symbol=NSE-NIFTY-26000-CE "
            "Side=CE Strike=26000 Entry=100.00 Open=105.00 Close=102.00 "
            "Qty=65 OrderPlaced=NO"
        )
        scheduler.NEXT_CANDLE_WARNING_EMAIL_GUARD.clear()
        with (
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {"send_on_signals": True, "signal_recipients": ["alerts@example.com"]},
            ),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_next_candle_warning(
                "NIFTYSupperBuy", line, script_config={"send_signal_emails": True}
            )
            scheduler.process_next_candle_warning(
                "NIFTYSupperBuy", line, script_config={"send_signal_emails": True}
            )

        send_email.assert_called_once()
        self.assertEqual(
            send_email.call_args.args[0],
            "[RED CANDLE WARNING] NIFTYSupperBuy CE 26000 at 2026-12-11T09:32:00",
        )
        self.assertIn("Next candle close: 102.00", send_email.call_args.args[1])
        self.assertIn("Red candle warning", send_email.call_args.kwargs["html_body"])
        self.assertEqual(
            send_email.call_args.kwargs["recipients"], ["alerts@example.com"]
        )

    def test_buy_email_has_standard_fields_and_bolds_only_signal(self):
        trade = scheduler.parse_trade_signal(
            "[TRADE SIGNAL] Script=NIFTYIntra Side=BUY "
            "Time=2026-11-19T09:40:00 Symbol=NIFTY-19Nov26-22500-CE "
            "Strike=22500 Price=7.00 Qty=50 OrderPlaced=NO Reason=entry"
        )
        with patch.object(scheduler, "send_email_notification") as send_email:
            scheduler.email_trade_signal("NIFTYINTRA", trade)

        subject, body = send_email.call_args.args[:2]
        self.assertEqual(subject, "[PAPER TRADE] NIFTYIntra BUY CE 22500 at 09:40")
        self.assertIn("Buy price: 7.00", body)
        self.assertIn("Quantity: 50", body)
        self.assertIn("Real order: No", body)
        html_body = send_email.call_args.kwargs["html_body"]
        self.assertIn("<strong>BUY</strong>", html_body)
        self.assertNotIn("<strong>7.00</strong>", html_body)

    def test_superbuy_email_uses_compact_subject_and_large_bold_heading(self):
        trade = scheduler.parse_trade_signal(
            "[TRADE SIGNAL] Script=SENSEXSupperBuy Side=BUY "
            "Time=2026-12-23T14:19:04 Symbol=SENSEX-24Dec26-82900-CE "
            "Strike=82900 Price=20.00 Qty=20 OrderPlaced=YES Reason=entry"
        )
        with patch.object(scheduler, "send_email_notification") as send_email:
            scheduler.email_trade_signal("SENSEXSUPPERBUY", trade)

        subject, body = send_email.call_args.args[:2]
        self.assertEqual(subject, "SENSEX 82900 CE BUY")
        self.assertIn("Script name: SENSEXSupperBuy", body)
        html_body = send_email.call_args.kwargs["html_body"]
        self.assertIn(
            '<h1 style="font-size: 24px; font-weight: 700;">SENSEX 82900 CE BUY</h1>',
            html_body,
        )
        self.assertIn("<tr><td>Script name</td><td>SENSEXSupperBuy</td></tr>", html_body)

    def test_gold_trade_emails_use_shared_instrument_format(self):
        buy = scheduler.parse_trade_signal(
            "[TRADE SIGNAL] Script=GOLDMINI Side=BUY "
            "Time=2026-12-29T20:08:02 Symbol=GOLDM-29Dec26-124000-PE "
            "Strike=124000 Price=254.50 Qty=10 Reason=Supertrend flip entry "
            "OrderPlaced=NO"
        )
        sell = scheduler.parse_trade_signal(
            "[TRADE SIGNAL] Script=GOLDMINI Side=SELL "
            "Time=2026-12-29T20:12:03 Symbol=GOLDM-29Dec26-124000-PE "
            "Strike=124000 Price=319.50 BuyAt=254.50 SellAt=319.50 "
            "Qty=10 PnL=650 HighestPrice=319.50 Reason=Supertrend exit "
            "OrderPlaced=NO"
        )

        with patch.object(scheduler, "send_email_notification") as send_email:
            scheduler.email_trade_signal("GOLDMINI", buy)
            scheduler.email_trade_signal("GOLDMINI", sell)

        self.assertEqual(
            [call.args[0] for call in send_email.call_args_list],
            ["GOLD 124000 PE BUY", "GOLD 124000 PE SELL"],
        )
        for call, action in zip(send_email.call_args_list, ("BUY", "SELL")):
            self.assertIn(f"Signal: {action}", call.args[1])
            self.assertIn(
                '<h1 style="font-size: 24px; font-weight: 700;">'
                f"GOLD 124000 PE {action}</h1>",
                call.kwargs["html_body"],
            )

    def test_gold_buy_signal_and_order_confirmation_send_one_email(self):
        trade_signal = (
            "[TRADE SIGNAL] Script=GOLDMINI Side=BUY "
            "Time=2026-12-29T20:08:02 Symbol=GOLDM-29Dec26-124000-PE "
            "Strike=124000 Price=254.50 Qty=10 Reason=Supertrend flip entry "
            "OrderPlaced=NO"
        )
        confirmation = (
            "[2026-12-29 20:08:03] [PAPER BUY TRACKED] "
            "GOLDM-29Dec26-124000-PE Qty=10 Price=254.50"
        )
        with (
            patch.dict(scheduler.TRADE_EVENT_EMAIL_GUARD, {}, clear=True),
            patch.dict(
                scheduler.CONFIG["email_notifications"],
                {"send_on_signals": True},
            ),
            patch.object(
                scheduler, "append_trade_to_report", return_value=(Path("trades.xlsx"), True)
            ),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_trade_signal(
                "GOLDMINI", trade_signal, script_config={"send_signal_emails": True}
            )
            scheduler.process_order_confirmation(
                "GOLDMINI", confirmation, script_config={"send_signal_emails": True}
            )

        send_email.assert_called_once()

    def test_gold_milestone_uses_shared_instrument_heading(self):
        line = (
            "[PRICE MILESTONE] Script=GOLDMINI Time=2026-12-29T20:10:04 "
            "Symbol=GOLDM-29Dec26-124000-PE Side=PE Strike=124000 "
            "Entry=254.50 Price=319.50 Qty=10 OrderPlaced=NO "
            "Move=+65.00 Direction=UP"
        )
        with (
            patch.dict(
                scheduler.CONFIG["email_notifications"], {"send_on_signals": True}
            ),
            patch.dict(scheduler.PRICE_MILESTONE_EMAIL_GUARD, {}, clear=True),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_price_milestone(
                "GOLDMINI", line, script_config={"send_signal_emails": True}
            )

        self.assertEqual(send_email.call_args.args[0], "GOLD PE 124000 Moved (+65)")
        self.assertIn("Price move: +65.00 points", send_email.call_args.args[1])
        self.assertIn(
            '<h1 style="font-size: 24px; font-weight: 700;">'
            "GOLD PE 124000 Moved (+65)</h1>",
            send_email.call_args.kwargs["html_body"],
        )

    def test_superbuy_price_move_subject_uses_compact_instrument_label(self):
        line = (
            "[PRICE MILESTONE] Script=NIFTYSupperBuy Basis=OPTION Time=2026-12-23T14:19:04 "
            "Symbol=NIFTY-29Dec26-26000-CE Side=CE Strike=26000 "
            "Entry=100.00 Price=110.00 Qty=65 OrderPlaced=YES "
            "Move=+10.00 Direction=UP"
        )
        with (
            patch.dict(scheduler.CONFIG["email_notifications"], {"send_on_signals": True}),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_price_milestone(
                "NIFTYSUPPERBUY", line, script_config={"send_signal_emails": True}
            )

        subject, body = send_email.call_args.args[:2]
        self.assertEqual(subject, "NIFTY CE 26000 Moved (+10)")
        self.assertIn("Script name: NIFTYSupperBuy", body)
        self.assertIn("Price move: +10.00 points", body)
        self.assertIn(
            '<h1 style="font-size: 24px; font-weight: 700;">'
            "NIFTY CE 26000 Moved (+10)</h1>",
            send_email.call_args.kwargs["html_body"],
        )

    def test_sell_email_uses_sell_price_and_includes_sell_details(self):
        trade = scheduler.parse_trade_signal(
            "[TRADE SIGNAL] Script=NIFTYIntra Side=SELL "
            "Time=2026-11-19T10:05:00 Symbol=NIFTY-19Nov26-22500-CE "
            "Strike=22500 Price=10.00 BuyAt=7.00 SellAt=10.00 "
            "Qty=50 PnL=150 HighestPrice=12.00 OrderPlaced=YES Reason=exit"
        )
        with patch.object(scheduler, "send_email_notification") as send_email:
            scheduler.email_trade_signal("NIFTYINTRA", trade)

        subject, body = send_email.call_args.args[:2]
        self.assertEqual(subject, "[LIVE TRADE] NIFTYIntra SELL CE 22500 at 10:05")
        self.assertIn("Entry: 7.00", body)
        self.assertIn("Sell price: 10.00", body)
        self.assertNotIn("Buy price:", body)
        self.assertIn("MA price recorded: 12.00", body)
        self.assertIn("PNL: 150", body)
        self.assertIn("Quantity: 50", body)

    def test_paper_order_confirmation_email_includes_quantity_and_price(self):
        line = (
            "[2026-11-19 09:40:00] [PAPER BUY TRACKED] "
            "CRUDEOILM-19Nov26-8000-CE Qty=10 Price=7.00"
        )
        with (
            patch.dict(scheduler.CONFIG["email_notifications"], {"send_on_signals": True}),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_order_confirmation(
                "OILMINI", line, script_config={"send_signal_emails": True}
            )

        subject, body = send_email.call_args.args[:2]
        self.assertEqual(subject, "[PAPER TRADE] OILMINI BUY CE 8000 at 09:40")
        self.assertIn("Buy price: 7.00", body)
        self.assertIn("Quantity: 10", body)
        self.assertIn("Real order: No", body)

    def test_confirmed_oil_sell_email_uses_actual_result_fields(self):
        line = (
            "[TRADE RESULT] Script=OILMINI Side=SELL Time=2026-11-19T10:05:00 "
            "Symbol=CRUDEOILM-19Nov26-8000-CE Strike=8000 BuyAt=7.00 "
            "SellAt=10.00 Qty=10 PnL=30 OrderPlaced=NO HighestPrice=12.00"
        )
        with (
            patch.dict(scheduler.CONFIG["email_notifications"], {"send_on_signals": True}),
            patch.object(scheduler, "send_email_notification") as send_email,
        ):
            scheduler.process_trade_result(
                "OILMINI", line, script_config={"send_signal_emails": True}
            )

        subject, body = send_email.call_args.args[:2]
        self.assertEqual(subject, "[PAPER TRADE] OILMINI SELL CE 8000 at 10:05")
        self.assertIn("Sell price: 10.00", body)
        self.assertIn("Quantity: 10", body)
        self.assertIn("MA price recorded: 12.00", body)
        self.assertIn("PNL: 30", body)

    def test_existing_trade_report_gains_peak_column_before_event_key(self):
        workbook = Workbook()
        sheet = workbook.active
        sheet.append((*scheduler.LEGACY_TRADE_REPORT_COLUMNS, "Event Key"))

        scheduler._prepare_trade_report_sheet(workbook, sheet, "legacy.xlsx")

        headers = tuple(next(sheet.iter_rows(min_row=1, max_row=1, values_only=True)))
        self.assertEqual(headers[:len(scheduler.TRADE_REPORT_COLUMNS)], scheduler.TRADE_REPORT_COLUMNS)
        self.assertEqual(headers[len(scheduler.TRADE_REPORT_COLUMNS)], "Event Key")
        self.assertTrue(
            sheet.column_dimensions[
                sheet.cell(row=1, column=len(scheduler.TRADE_REPORT_COLUMNS) + 1).column_letter
            ].hidden
        )
        workbook.close()

    def test_daily_events_are_kept_and_monthly_report_has_one_trade_row(self):
        signals = [
            (
                "[TRADE SIGNAL] Script=SENSEXINTRA Side=BUY "
                "Time=2026-11-18T09:59:03 Symbol=SENSEX-19Nov26-82300-CE "
                "Strike=82300 Price=361.00 Qty=80 Reason=Supertrend flip entry OrderPlaced=NO"
            ),
            (
                "[TRADE SIGNAL] Script=SENSEXINTRA Side=SELL "
                "Time=2026-11-18T10:00:03 Symbol=SENSEX-19Nov26-82300-CE "
                "Strike=82300 Price=325.00 Qty=80 BuyAt=361.00 SellAt=325.00 "
                "PnL=-2880.00 Reason=LSL OrderPlaced=NO"
            ),
        ]

        with TemporaryDirectory() as temp_dir:
            temp_path = Path(temp_dir)
            with (
                patch.object(scheduler, "RUN_LOG_DIR", temp_path),
                patch.object(scheduler, "MONTHLY_REPORT_DIR", temp_path / "monthly"),
            ):
                for signal in signals:
                    trade = scheduler.parse_trade_signal(signal)
                    scheduler.append_trade_to_report("SENSEXINTRA", trade)
                    scheduler.append_trade_to_monthly_report("SENSEXINTRA", trade)

                daily_path = temp_path / "trades_SENSEXINTRA_20261118.xlsx"
                monthly_path = temp_path / "monthly" / "SENSEX_2026_11.xlsx"
                self.assertEqual(scheduler._trade_report_summary(daily_path), (2, 1, 1, 0))
                self.assertEqual(len(scheduler._trade_report_rows(daily_path)), 2)
                monthly_rows = scheduler._trade_report_rows(monthly_path)
                self.assertEqual(len(monthly_rows), 1)
                self.assertEqual(monthly_rows[0]["Buy Reason"], "Supertrend flip entry")
                self.assertEqual(monthly_rows[0]["Sell Reason"], "LSL")
                self.assertEqual(monthly_rows[0]["Real Order (YES/NO)"], "NO")

    def test_monthly_report_uses_existing_position_and_red_warning_events(self):
        buy = scheduler.parse_trade_signal(
            "[TRADE SIGNAL] Script=NIFTYSupperBuy Side=BUY "
            "Time=2026-11-18T11:19:00 Symbol=NIFTY-19Nov26-25400-PE "
            "Strike=25400 Price=29.20 Qty=130 Reason=Supertrend entry OrderPlaced=YES"
        )
        sell = scheduler.parse_trade_signal(
            "[TRADE SIGNAL] Script=NIFTYSupperBuy Side=SELL "
            "Time=2026-11-18T13:21:00 Symbol=NIFTY-19Nov26-25400-PE "
            "Strike=25400 Price=105.55 Qty=130 SellAt=105.55 PnL=9899.50 "
            "HighestPrice=152.70 Reason=Supertrend exit OrderPlaced=NO"
        )

        with TemporaryDirectory() as temp_dir:
            with patch.object(scheduler, "MONTHLY_REPORT_DIR", Path(temp_dir)):
                report_path = scheduler.append_trade_to_monthly_report("NIFTYSupperBuy", buy)
                scheduler.process_monthly_position_track(
                    "NIFTYSupperBuy",
                    "[POSITION TRACK] Time=2026-11-18T11:20:00 "
                    "Symbol=NIFTY-19Nov26-25400-PE CurrentPrice=45",
                )
                scheduler.process_monthly_option_snapshot(
                    "NIFTYSupperBuy",
                    "[2026-11-18 11:20:00] [OPTION] NIFTY-19Nov26-25400-PE "
                    "Price=25 Open=30 Low=20 ST=28 Signal=NO_SIGNAL",
                )
                scheduler.process_monthly_position_track(
                    "NIFTYSupperBuy",
                    "[POSITION TRACK] Time=2026-11-18T11:21:00 "
                    "Symbol=NIFTY-19Nov26-25400-PE CurrentPrice=152.70",
                )
                scheduler.process_monthly_position_track(
                    "NIFTYSupperBuy",
                    "[POSITION TRACK] Time=2026-11-18T11:22:00 "
                    "Symbol=NIFTY-19Nov26-25400-PE CurrentPrice=180",
                )
                scheduler.process_monthly_red_candle(
                    {
                        "Script": "NIFTYSupperBuy",
                        "Time": "2026-11-18T11:21:00",
                        "Symbol": "NIFTY-19Nov26-25400-PE",
                        "Strike": "25400",
                        "Open": "30",
                        "Close": "25",
                    }
                )
                scheduler.process_monthly_red_candle(
                    {
                        "Script": "NIFTYSupperBuy",
                        "Time": "2026-11-18T11:22:00",
                        "Symbol": "NIFTY-19Nov26-25400-PE",
                        "Strike": "25400",
                        "Open": "101",
                        "Close": "99",
                    }
                )
                scheduler.append_trade_to_monthly_report("NIFTYSupperBuy", sell)
                rows = scheduler._trade_report_rows(report_path)

        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["Trade Date"], "2026-11-18")
        self.assertEqual(row["CE/PE"], "PE")
        self.assertEqual(row["Buy Time"], "11:19")
        self.assertEqual(row["Sell Time"], "13:21")
        self.assertEqual(row["Max Price"], 180)
        self.assertEqual(row["Max Price Time"], "11:22")
        self.assertEqual(row["First Red Candle Time"], "11:20")
        self.assertEqual(row["PnL (INR)"], 9899.5)
        self.assertEqual(row["Real Order (YES/NO)"], "YES")

    def test_monthly_reports_are_emailed_then_rotated_once(self):
        report_month = datetime(2026, 12, 1, 9, 0, tzinfo=scheduler.get_ist_time().tzinfo)
        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "MONTHLY_REPORT_DIR", Path(temp_dir)),
                patch.object(scheduler, "send_email_notification", return_value=True) as send_email,
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {
                        "daily_summary_recipients": ["gence@example.com"],
                        "monthly_summary_recipients": [],
                    },
                ),
            ):
                previous_paths = scheduler._ensure_monthly_reports(
                    datetime(2026, 11, 1, tzinfo=report_month.tzinfo)
                )

                self.assertTrue(scheduler.send_due_monthly_reports(report_month))

                current_paths = [
                    Path(temp_dir) / "NIFTY_2026_12.xlsx",
                    Path(temp_dir) / "SENSEX_2026_12.xlsx",
                ]
                self.assertEqual(
                    send_email.call_args.kwargs["attachment_paths"],
                    previous_paths,
                )
                self.assertEqual(
                    send_email.call_args.kwargs["recipients"],
                    ["gence@example.com"],
                )
                self.assertTrue(all(path.exists() for path in current_paths))
                self.assertTrue(all(not path.exists() for path in previous_paths))
                self.assertFalse(scheduler.send_due_monthly_reports(report_month))
                self.assertEqual(send_email.call_count, 1)

    def test_monthly_report_does_not_send_after_first_day(self):
        report_day = datetime(2026, 12, 2, 10, 0, tzinfo=scheduler.get_ist_time().tzinfo)
        with TemporaryDirectory() as temp_dir:
            with (
                patch.object(scheduler, "MONTHLY_REPORT_DIR", Path(temp_dir)),
                patch.object(scheduler, "send_email_notification") as send_email,
                patch.object(scheduler, "_ensure_monthly_reports") as ensure_reports,
            ):
                self.assertFalse(scheduler.send_due_monthly_reports(report_day))
                send_email.assert_not_called()
                ensure_reports.assert_not_called()

    def test_monthly_report_email_failure_keeps_workbooks_and_alerts_once(self):
        report_day = datetime(2026, 12, 1, 10, 0, tzinfo=scheduler.get_ist_time().tzinfo)
        with TemporaryDirectory() as temp_dir:
            report_dir = Path(temp_dir)
            attachments = [
                report_dir / "NIFTY_2026_11.xlsx",
                report_dir / "SENSEX_2026_11.xlsx",
            ]
            for attachment in attachments:
                attachment.write_text("workbook", encoding="utf-8")
            with (
                patch.object(scheduler, "MONTHLY_REPORT_DIR", report_dir),
                patch.object(scheduler, "_ensure_monthly_reports", return_value=attachments),
                patch.object(
                    scheduler,
                    "send_email_notification",
                    side_effect=[False, True, False],
                ) as send_email,
                patch.dict(
                    scheduler.CONFIG["email_notifications"],
                    {
                        "error_recipients": ["alerts@example.com"],
                        "monthly_summary_recipients": [],
                        "daily_summary_recipients": ["summary@example.com"],
                    },
                ),
            ):
                self.assertFalse(scheduler.send_due_monthly_reports(report_day))
                self.assertTrue(all(path.exists() for path in attachments))
                alert_call = send_email.call_args_list[1]
                self.assertIn("MONTHLY REPORT ERROR", alert_call.args[0])
                self.assertIn(str(attachments[0]), alert_call.args[1])
                self.assertEqual(
                    alert_call.kwargs["recipients"],
                    ["alerts@example.com"],
                )
                self.assertFalse(scheduler.send_due_monthly_reports(report_day))
                self.assertEqual(send_email.call_count, 3)
                self.assertTrue(all(path.exists() for path in attachments))


if __name__ == "__main__":
    unittest.main()
