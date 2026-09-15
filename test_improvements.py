import os
import json
import time
from chartink_screener_strategy import ChartinkScreenerStrategy

class MockMConnect:
    """Mock mConnect API to test cascade fallbacks, orders, and LTP."""
    def __init__(self, mis_fail=False, mtf_fail=False, cnc_fail=False):
        self.mis_fail = mis_fail
        self.mtf_fail = mtf_fail
        self.cnc_fail = cnc_fail
        self.orders_placed = []

    def place_order(self, _variety, _tradingsymbol, _exchange, _transaction_type, _order_type, _quantity, _product, _validity, _price, _trigger_price, _disclosed_quantity, _tag):
        self.orders_placed.append({
            'txn': _transaction_type,
            'symbol': _tradingsymbol,
            'product': _product,
            'price': _price,
            'qty': _quantity
        })
        if _transaction_type == "BUY":
            if _product == "MIS" and self.mis_fail:
                return {'status': 'error', 'message': 'RMS: Margin Shortfall / MIS not allowed'}
            if _product == "MTF" and self.mtf_fail:
                return {'status': 'error', 'message': 'RMS: MTF not allowed for this symbol'}
            if _product == "CNC" and self.cnc_fail:
                return {'status': 'error', 'message': 'RMS: Insufficient Delivery Cash'}

        return {
            'status': 'success',
            'message': 'Order Success',
            'data': {'order_id': f'TEST_ORD_{int(time.time() * 1000)}'}
        }

    def get_order_details(self, order_id, segment="E"):
        return None

    def get_net_position(self):
        return {'status': 'success', 'data': []}

    def get_ltp(self, ltp_input):
        return {'status': 'success', 'data': {}}


def test_cascade_execution():
    print("--- Test 1: Cascade Buy Execution (MIS -> MTF -> CNC) ---")

    # Case A: MIS succeeds
    mock_api = MockMConnect(mis_fail=False, mtf_fail=False, cnc_fail=False)
    strat = ChartinkScreenerStrategy(mock_api, paper_trading=False, product_cascade=['MIS', 'MTF', 'CNC'])
    resp, prod = strat._place_buy_cascade("TATAMOTORS-EQ", 1, 1000.0)
    assert prod == "MIS", f"Expected MIS, got {prod}"
    print("[PASS] Case A: MIS succeeded directly.")

    # Case B: MIS fails -> MTF succeeds
    mock_api = MockMConnect(mis_fail=True, mtf_fail=False, cnc_fail=False)
    strat = ChartinkScreenerStrategy(mock_api, paper_trading=False, product_cascade=['MIS', 'MTF', 'CNC'])
    resp, prod = strat._place_buy_cascade("RELIANCE-EQ", 1, 3000.0)
    assert prod == "MTF", f"Expected MTF fallback, got {prod}"
    assert len(mock_api.orders_placed) == 2
    assert mock_api.orders_placed[0]['product'] == "MIS"
    assert mock_api.orders_placed[1]['product'] == "MTF"
    print("[PASS] Case B: MIS failed -> successfully cascaded to MTF.")

    # Case C: MIS and MTF fail -> CNC succeeds
    mock_api = MockMConnect(mis_fail=True, mtf_fail=True, cnc_fail=False)
    strat = ChartinkScreenerStrategy(mock_api, paper_trading=False, product_cascade=['MIS', 'MTF', 'CNC'])
    resp, prod = strat._place_buy_cascade("INFY-EQ", 1, 1800.0)
    assert prod == "CNC", f"Expected CNC fallback, got {prod}"
    assert len(mock_api.orders_placed) == 3
    assert mock_api.orders_placed[0]['product'] == "MIS"
    assert mock_api.orders_placed[1]['product'] == "MTF"
    assert mock_api.orders_placed[2]['product'] == "CNC"
    print("[PASS] Case C: MIS & MTF failed -> successfully cascaded to Delivery (CNC).")

    # Case D: All tiers fail
    mock_api = MockMConnect(mis_fail=True, mtf_fail=True, cnc_fail=True)
    strat = ChartinkScreenerStrategy(mock_api, paper_trading=False, product_cascade=['MIS', 'MTF', 'CNC'])
    resp, prod = strat._place_buy_cascade("PENNY-EQ", 1, 10.0)
    assert resp is None and prod is None, "Expected None when all tiers fail"
    print("[PASS] Case D: Handled complete cascade rejection cleanly.")


def test_matching_product_exit():
    print("\n--- Test 2: Matching Product on Exit ---")
    mock_api = MockMConnect()
    strat = ChartinkScreenerStrategy(mock_api, paper_trading=False)

    pos = {
        'symbol': 'HDFCBANK',
        'trading_symbol': 'HDFCBANK-EQ',
        'token': '12345',
        'int_token': 12345,
        'exchange': 'NSE',
        'product_type': 'MTF',
        'entry_price': 1600.0,
        'highest_price': 1600.0,
        'current_sl': 1576.0,
        'target_price': 1648.0,
        'quantity': 5
    }
    strat.positions[12345] = pos
    strat._exit_position(pos, 1650.0, reason="TARGET_HIT")

    assert len(mock_api.orders_placed) == 1
    exit_ord = mock_api.orders_placed[0]
    assert exit_ord['txn'] == "SELL"
    assert exit_ord['product'] == "MTF", f"Expected MTF exit product, got {exit_ord['product']}"
    assert int(exit_ord['qty']) == 5
    assert 12345 not in strat.positions
    print("[PASS] Position bought on MTF correctly exited with MTF SELL order.")


def test_sl_tp_tsl_and_breakeven():
    print("\n--- Test 3: Stoploss, Target, Trailing SL, and Breakeven Lock-in ---")
    mock_api = MockMConnect()
    strat = ChartinkScreenerStrategy(
        mock_api,
        paper_trading=True,
        sl_percentage=1.5,
        tp_percentage=3.0,
        trailing_sl_percentage=0.5,
        move_sl_to_cost_at_pct=1.0
    )

    entry_price = 100.0
    initial_sl = 98.5
    target = 103.0
    pos = {
        'symbol': 'XYZ',
        'trading_symbol': 'XYZ-EQ',
        'token': '999',
        'int_token': 999,
        'exchange': 'NSE',
        'product_type': 'MIS',
        'entry_price': entry_price,
        'highest_price': entry_price,
        'initial_sl': initial_sl,
        'current_sl': initial_sl,
        'target_price': target,
        'quantity': 1,
        'sl_moved_to_cost': False
    }
    strat.positions[999] = pos

    # Step 1: Price climbs to 101.2 (+1.2%) -> Breakeven locks in SL at cost 100.0
    strat._evaluate_position_price(pos, 101.2, source="TEST")
    assert pos['sl_moved_to_cost'] is True
    assert pos['current_sl'] >= 100.0, f"Expected SL >= 100.0, got {pos['current_sl']}"
    print(f"[PASS] Breakeven Lock-in: SL moved to cost {pos['current_sl']:.2f}")

    # Step 2: Price climbs to 102.5 (+2.5%) -> Trailing SL ratchets up: 102.5 * 0.995 = 101.99
    strat._evaluate_position_price(pos, 102.5, source="TEST")
    expected_tsl = round(102.5 * 0.995, 2)
    assert pos['current_sl'] == expected_tsl, f"Expected {expected_tsl}, got {pos['current_sl']}"
    print(f"[PASS] Trailing SL ratcheted to {pos['current_sl']:.2f} (Peak: 102.50)")

    # Step 3: Price drops to 101.8 (< 101.99) -> triggers exit
    exited = strat._evaluate_position_price(pos, 101.8, source="TEST")
    assert exited is True
    assert 999 not in strat.positions
    print("[PASS] Trailing SL triggered exit successfully when price dropped below trailed level.")


def test_target_hit():
    print("\n--- Test 4: Target Hit Execution ---")
    mock_api = MockMConnect()
    strat = ChartinkScreenerStrategy(mock_api, paper_trading=True, tp_percentage=3.0)
    pos = {
        'symbol': 'ABC',
        'trading_symbol': 'ABC-EQ',
        'token': '888',
        'int_token': 888,
        'exchange': 'NSE',
        'product_type': 'MIS',
        'entry_price': 100.0,
        'highest_price': 100.0,
        'current_sl': 98.5,
        'target_price': 103.0,
        'quantity': 1
    }
    strat.positions[888] = pos
    exited = strat._evaluate_position_price(pos, 103.2, source="TEST")
    assert exited is True
    assert 888 not in strat.positions
    print("[PASS] Target hit triggered exit successfully at 103.20 (Target: 103.00).")


def test_position_persistence():
    print("\n--- Test 5: State Persistence (.cache/chartink_positions.json) ---")
    mock_api = MockMConnect()
    strat1 = ChartinkScreenerStrategy(mock_api, paper_trading=True)
    pos = {
        'symbol': 'PERSIST_STOCK',
        'trading_symbol': 'PERSIST_STOCK-EQ',
        'token': '777',
        'int_token': 777,
        'exchange': 'NSE',
        'product_type': 'MTF',
        'entry_price': 500.0,
        'highest_price': 520.0,
        'current_sl': 517.4,
        'target_price': 535.0,
        'quantity': 10,
        'sl_moved_to_cost': True
    }
    strat1.positions[777] = pos
    strat1._save_positions()
    assert os.path.exists(".cache/chartink_positions.json")

    # New instance should reload the saved position
    strat2 = ChartinkScreenerStrategy(mock_api, paper_trading=True)
    assert 777 in strat2.positions, "Failed to restore position in new instance"
    restored = strat2.positions[777]
    assert restored['product_type'] == 'MTF'
    assert restored['current_sl'] == 517.4
    assert restored['sl_moved_to_cost'] is True
    print("[PASS] Position successfully persisted to disk and restored across instances.")

    # Clean up test position
    if 777 in strat2.positions:
        del strat2.positions[777]
        strat2._save_positions()


if __name__ == "__main__":
    test_cascade_execution()
    test_matching_product_exit()
    test_sl_tp_tsl_and_breakeven()
    test_target_hit()
    test_position_persistence()
    print("\n================ ALL TESTS PASSED SUCCESSFULLY! ================")
