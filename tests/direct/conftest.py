import hashlib

import pytest

from tests.direct.judge import ScriptedJudge

EXTRA_ACCOUNT_BALANCE = 10**21  # 1000 GEN: far more than any test deposits plus v0.6 tx fees


@pytest.fixture
def actors(direct_accounts, direct_vm):
    """Ten framework accounts plus twelve funded deterministic extras for capacity tests.

    genlayer-test 0.30.0 charges transaction fees against the sender's native balance, and only
    the ten framework accounts start funded. The ``janus-extra-*`` accounts are therefore funded
    here, otherwise a test that needs more than ten actors fails on fees, not on contract logic.
    """
    extra = [hashlib.sha256(f"janus-extra-{i}".encode()).digest()[:20] for i in range(12)]
    for account in extra:
        direct_vm.deal(account, EXTRA_ACCOUNT_BALANCE)
    return list(direct_accounts) + extra


@pytest.fixture
def judge(monkeypatch):
    """Install the scripted judge as the network's LLM and deliver its answers as text.

    GenVM v0.4 hands ``exec_prompt(..., response_format="json")`` the model answer as a JSON
    *string* and parses it in the SDK, so the judge answers with text, exactly like the network.
    """
    from gltest.direct import wasi_mock

    scripted = ScriptedJudge()

    def handle(vm, data):
        return {"ok": scripted.respond(data.get("prompt", ""))}

    monkeypatch.setattr(wasi_mock, "_handle_llm_request", handle)
    return scripted
