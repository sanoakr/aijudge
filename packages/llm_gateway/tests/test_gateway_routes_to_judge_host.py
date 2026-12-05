"""観点の重さが名指したホストへ送る（`JudgeModel.base_url`・2026-12-05）。

重いモデルを載せたノードが共有の主系の後ろに無い構成のためにある。守ることは 3 つ。

- 名指したホストを主系にし、共有の主系には送らない
- ホストが落ちたら、`fallback_model` があるときだけ共有の経路へそのモデルで回る
- 学内と認められないホストには、何も送らずに断る（P7）
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from aijudge_llm_gateway import (
    JUDGE_HOST_PROVIDER_NAME,
    DataClass,
    LlmError,
    LlmGateway,
    LlmRequest,
    PolicyViolation,
    PromptTemplate,
    ProviderCapabilities,
    ScriptedProvider,
)
from aijudge_llm_gateway.locality import ENV_LOCAL_DOMAINS

HOST = "http://llm.example.ac.jp:11434"
PROMPT = PromptTemplate(name="t", version="1", template="{x}")


class Answer(BaseModel):
    ok: bool


class _Down:
    """繋がらないホスト。呼ばれた回数だけ数える。"""

    capabilities = ProviderCapabilities(local=True)

    def __init__(self, name: str = JUDGE_HOST_PROVIDER_NAME) -> None:
        self.name = name
        self.calls: list[LlmRequest] = []

    def complete(self, request: LlmRequest) -> None:
        self.calls.append(request)
        raise LlmError(f"{self.name}: connection refused")


class _Hosts:
    """`host_provider` の替え玉。URL ごとに用意したプロバイダを返し、作った回数を数える。"""

    def __init__(self, providers: dict[str, object] | None = None) -> None:
        self.providers = providers or {}
        self.made: list[str] = []

    def __call__(self, base_url: str):
        self.made.append(base_url)
        return self.providers[base_url]


def _call(gateway: LlmGateway, **kwargs: object):
    return gateway.complete_structured(
        PROMPT,
        Answer,
        model="large-model",
        data_class=DataClass.PERSONAL,
        x="提出物",
        **kwargs,  # type: ignore[arg-type]
    )


def test_a_named_host_is_the_primary_and_the_shared_primary_is_not_called() -> None:
    shared = ScriptedProvider([], name="primary")
    host = ScriptedProvider(['{"ok": true}'], name=JUDGE_HOST_PROVIDER_NAME)
    gateway = LlmGateway(shared, host_provider=_Hosts({HOST: host}))

    result = _call(gateway, base_url=HOST)

    assert result.value.ok
    assert host.calls[0].model == "large-model"
    assert shared.calls == []
    # 実際に答えたのが名指したホストだと記録に残る（P8）
    assert result.provider == JUDGE_HOST_PROVIDER_NAME


def test_without_a_host_the_shared_route_answers_as_before() -> None:
    shared = ScriptedProvider(['{"ok": true}'], name="primary")
    hosts = _Hosts()
    result = _call(LlmGateway(shared, host_provider=hosts))
    assert result.provider == "primary"
    assert hosts.made == []


def test_a_down_host_falls_back_to_the_shared_route_with_the_fallback_model() -> None:
    shared = ScriptedProvider(['{"ok": true}'], name="primary")
    host = _Down()
    gateway = LlmGateway(shared, host_provider=_Hosts({HOST: host}))

    result = _call(gateway, base_url=HOST, fallback_model="small-model")

    assert len(host.calls) == 1
    assert shared.calls[0].model == "small-model"
    # 答えたのは共有の経路だと記録に残る（P8）
    assert result.provider == "primary"
    assert result.model_id == "small-model"


def test_a_down_host_without_a_fallback_model_does_not_fall_back() -> None:
    """共有の経路に同じモデルがある保証は無い。回さずに失敗させ、人に回す。"""
    shared = ScriptedProvider(['{"ok": true}'], name="primary")
    gateway = LlmGateway(shared, host_provider=_Hosts({HOST: _Down()}))

    with pytest.raises(LlmError):
        _call(gateway, base_url=HOST)
    assert shared.calls == []


def test_a_host_that_is_not_local_is_refused_before_anything_is_sent() -> None:
    shared = ScriptedProvider([], name="primary")
    outside = ScriptedProvider(['{"ok": true}'], name=JUDGE_HOST_PROVIDER_NAME, local=False)
    gateway = LlmGateway(shared, host_provider=_Hosts({HOST: outside}))

    with pytest.raises(PolicyViolation):
        _call(gateway, base_url=HOST, fallback_model="small-model")
    assert outside.calls == []
    assert shared.calls == []


def test_the_default_host_provider_decides_locality_from_the_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """替え玉なしの経路。学内と認めるドメインに無い名前は送る前に断る。"""
    monkeypatch.delenv(ENV_LOCAL_DOMAINS, raising=False)
    gateway = LlmGateway(ScriptedProvider([], name="primary"))
    with pytest.raises(PolicyViolation):
        _call(gateway, base_url=HOST)


def test_the_default_host_provider_accepts_a_permitted_domain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENV_LOCAL_DOMAINS, "example.ac.jp")
    gateway = LlmGateway(ScriptedProvider([], name="primary"))
    route = gateway._route(HOST, "small-model")
    assert route.capabilities.local
    assert route.name == JUDGE_HOST_PROVIDER_NAME


def test_a_host_is_made_once_and_reused() -> None:
    host = ScriptedProvider(['{"ok": true}'] * 3, name=JUDGE_HOST_PROVIDER_NAME)
    hosts = _Hosts({HOST: host})
    gateway = LlmGateway(ScriptedProvider([], name="primary"), host_provider=hosts)
    _call(gateway, base_url=HOST)
    _call(gateway, base_url=HOST, fallback_model="small-model")
    _call(gateway, base_url=HOST)
    assert hosts.made == [HOST]
    assert len(host.calls) == 3


def test_self_consistency_sends_every_sample_to_the_host() -> None:
    shared = ScriptedProvider([], name="primary")
    host = ScriptedProvider(['{"ok": true}'] * 3, name=JUDGE_HOST_PROVIDER_NAME)
    gateway = LlmGateway(shared, host_provider=_Hosts({HOST: host}))
    result = gateway.sample_structured(
        PROMPT,
        Answer,
        model="large-model",
        data_class=DataClass.PERSONAL,
        samples=3,
        key="ok",
        base_url=HOST,
        x="提出物",
    )
    assert len(host.calls) == 3
    assert shared.calls == []
    assert result.provider == JUDGE_HOST_PROVIDER_NAME
