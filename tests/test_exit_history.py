import pytest
from trenddesk.app import strategy_trade


def trade():
    return {'id': 'owned', 'quantity': '.03', 'initial_quantity': '.04', 'entry_price': 3000,
            'direction': 'LONG', 'entry_time': 1000, 'exit_confirmed_at': 9000,
            'exit_orders': [{'order_id': 'maker'}, {'order_id': 'taker'}], 'exit_order_id': 'taker'}


def rows():
    return {'maker': {'quantity': .01, 'exit_price': 3100, 'fees': .1, 'pnl': .9, 'closed_at': 7000},
            'taker': {'quantity': .03, 'exit_price': 3200, 'fees': .2, 'pnl': 5.8, 'closed_at': 8000}}


def test_maker_and_taker_exit_legs_are_combined_without_double_counting():
    result = strategy_trade(trade(), rows())
    assert result['quantity'] == .04 and result['status'] == 'CLOSED'
    assert result['pnl'] == pytest.approx(6.7)
    assert result['fees'] == pytest.approx(.3)
    assert result['exit_price'] == 3175
    assert result['closed_at'] == 8000


def test_missing_leg_or_stop_remainder_never_report_partial_pnl_as_total():
    source = rows()
    source.pop('taker')
    result = strategy_trade(trade(), source)
    assert result['status'] == 'CLOSED · PNL PENDING'
    assert result['pnl'] is None and result['exit_price'] is None
    closed_by_stop = trade() | {'exit_orders': [{'order_id': 'maker'}], 'exit_order_id': None}
    assert strategy_trade(closed_by_stop, source)['pnl'] is None


def test_legacy_single_exit_and_missing_fees():
    old = trade() | {'quantity': '.04'}
    old.pop('initial_quantity')
    old.pop('exit_orders')
    source = {'taker': rows()['taker'] | {'quantity': .04, 'fees': None}}
    result = strategy_trade(old, source)
    assert result['status'] == 'CLOSED' and result['pnl'] == 5.8
    assert result['fees'] is None


def test_unfilled_cancelled_maker_leg_does_not_require_nonexistent_pnl_row():
    original = trade() | {'exit_orders': [{'order_id': 'maker', 'filled_quantity': '0'},
                                          {'order_id': 'taker', 'filled_quantity': '.04'}]}
    source = {'taker': rows()['taker'] | {'quantity': .04}}
    assert strategy_trade(original, source)['status'] == 'CLOSED'
