"""Exercise the full refresh loop with the production position parser and an offline Bybit transport."""
from copy import deepcopy

import httpx
import pytest

from trenddesk.exchange import BybitClient
from trenddesk.runtime import Runtime
from trenddesk.settings import Settings
from test_runtime_recovery import OneIteration


@pytest.mark.parametrize(("bad_result", "ret_code"), [
    ({"list": []}, 0),
    ({"list": [{"symbol": "ETHUSDT", "size": "?", "positionIdx": 0}]}, 0),
    ({"list": [{"symbol": "BTCUSDT", "size": "1", "positionIdx": 0, "side": "Buy"}]}, 0),
    ({}, 10005),
])
def test_account_loop_preserves_owner_intent_for_missing_position_evidence(
    tmp_path, bad_result, ret_code
):
    def serve(req):
        path = req.url.path
        params = req.url.params
        assert req.method == "GET"
        code = 0
        if path == "/v5/market/tickers":
            result = {"category": "linear", "list": [{"symbol": params["symbol"]}]}
        elif path == "/v5/account/info":
            result = {"marginMode": "ISOLATED_MARGIN"}
        elif path == "/v5/account/wallet-balance":
            result = {"list": [{"accountType": "UNIFIED", "coin": []}]}
        elif path == "/v5/position/list":
            if "symbol" in params:
                result = {"category": "linear", **bad_result}
                code = ret_code
            else:
                result = {"category": "linear", "list": []}
        else:
            raise AssertionError(path)
        return httpx.Response(200, json={"retCode": code, "result": result})

    client = BybitClient("mock", "mock", transport=httpx.MockTransport(serve), read_retries=0)
    service = Runtime(Settings(tmp_path, "https://test.invalid", "", worker_enabled=False), client=client)
    try:
        service.execution.update(live_enabled=True, entries_paused=False)
        service.last_meta = service.started_at
        prior_account = deepcopy(service.account)
        service.stopping = OneIteration()
        service.run()
        assert service.execution["halted"] is False
        assert service.execution["entries_paused"] is False
        assert service.execution["api_outage"]["sources"]["data_refresh"]["status"] == "retrying"
        assert service.account == prior_account
    finally:
        client.close()
        service.store.close()
