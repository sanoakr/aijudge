"""LLM ゲートウェイ（S6）。

責務は 4 つ。

1. **ポリシールーティング（P7）** — 学習者データを含むプロンプトは
   ローカルプロバイダにしか流さない。設定ミスは例外にする。
2. **構造化出力の保証（P4）** — スキーマ制約は当てにできない（実測で、
   同じ ollama でも MLX ランナーは `format` を無視した）。
   受け取った文字列から JSON を取り出し、pydantic で検証し、
   失敗したら誤りを添えて再試行する。
3. **バージョン記録（P8）** — どのプロンプト版・どのモデルで出したかを
   呼び出し側に返す。GradingContext に載せて再現可能にするため。
4. **自己一貫性** — 同じ問いを複数回サンプリングし、一致度を確信度にする。
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Sequence
from typing import TypeVar

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .provider import EmbeddingProvider, FallbackProvider, OllamaProvider, Provider
from .types import (
    CapabilityMismatch,
    ChatMessage,
    DataClass,
    EmbeddingRequest,
    LlmError,
    LlmRequest,
    OutputTruncated,
    PolicyViolation,
    StructuredOutputError,
    Usage,
)

#: 出力が上限に達して切れたことを表す終了理由。ollama も OpenAI 互換も
#: この名前を使う。**知らない名前は「切れていない」として扱う** ── 知らない
#: 理由で採点を止めるより、スキーマ検証に落とした方が安全側である。
TRUNCATED_FINISH_REASONS = frozenset({"length"})

T = TypeVar("T", bound=BaseModel)

#: 観点の重さが名指したホスト（`base_url`）に付ける名前。`StructuredResult.provider`
#: に入り、採点の出所（P8）に「共有の主系・従系ではなく、名指したホストが答えた」と残る。
#: どのホストかは同じ記録の `judge_model.base_url` にある。
JUDGE_HOST_PROVIDER_NAME = "judge_host"


def _ollama_host(base_url: str) -> Provider:
    """名指されたホストのプロバイダ。学内かどうかは URL から決まる（`is_local_url`）。"""
    return OllamaProvider(base_url, name=JUDGE_HOST_PROVIDER_NAME)


_FENCE_RE = re.compile(r"```(?:json)?\s*(?P<body>.*?)```", re.DOTALL)


def extract_json(text: str) -> str:
    """モデル出力から JSON 本体を取り出す。

    制約デコードが効かないプロバイダは、コードフェンスや前置きを付けてくる。
    ここを緩めに実装しておかないと、内容は正しいのに形式で落ちる。

    **フェンスを剥がすのは、テキストがフェンスで始まっているときだけ。**
    以前は `search` で本文のどこにあっても拾っていたので、**JSON 文字列の中の
    コードフェンスを外側の囲みと取り違えていた** ── 参照解答を返す構造化出力
    （`GeneratedCases.reference_solution`）は、モデルが素直にコードを
    ```c で囲むほど確実に壊れた。3 回の再試行も毎回同じところで落ちる（#52）。
    """
    text = text.strip()
    # 完全な JSON がそのまま来ているなら、何も剥がさない。
    if text.startswith("{") and text.endswith("}"):
        return text

    fenced = _FENCE_RE.match(text)
    if fenced:
        text = fenced.group("body").strip()
    if text.startswith("{") and text.endswith("}"):
        return text

    # 最初に現れる釣り合いの取れたオブジェクトを拾う。
    depth = 0
    start = -1
    in_string = False
    escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0 and start >= 0:
                return text[start : index + 1]
    return text


class PromptTemplate(BaseModel):
    """バージョン付きプロンプト。

    版を付けるのは再現性のため（P8）。文面を直したら必ず版を上げる。
    版を上げずに文面を変えると、過去の採点が何で出たか分からなくなる。
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    system: str | None = None
    template: str = Field(min_length=1)

    @property
    def id(self) -> str:
        return f"{self.name}@{self.version}"

    def render(self, **values: object) -> tuple[ChatMessage, ...]:
        body = self.template.format(**values)
        messages: list[ChatMessage] = []
        if self.system:
            messages.append(ChatMessage(role="system", content=self.system))
        messages.append(ChatMessage(role="user", content=body))
        return tuple(messages)


class StructuredResult[TModel: BaseModel](BaseModel):
    """構造化呼び出しの結果と、再現に必要な出所。"""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    value: TModel
    model_id: str
    prompt_id: str
    provider: str
    attempts: int
    usage: Usage
    # 自己一貫性で複数回サンプリングしたときの、採用値への一致割合。
    agreement: float = 1.0
    samples: int = 1


class LlmGateway:
    """プロバイダの前段。アプリはここしか呼ばない。

    観点の重さが別のホストを名指したとき（`JudgeModel.base_url`）の経路も、
    ここで組む（`_route`）。評価器はゲートウェイを 1 つしか持たず、ホストごとに
    ゲートウェイを作り分ける場所が評価器の外に無い ── だからホストのプロバイダを
    URL ごとに作って覚えておくのはゲートウェイの仕事にした。`host_provider` は
    その作り方で、試験では替え玉を渡す。
    """

    def __init__(
        self,
        provider: Provider,
        *,
        max_attempts: int = 3,
        host_provider: Callable[[str], Provider] | None = None,
    ) -> None:
        self._provider = provider
        self._max_attempts = max_attempts
        self._host_provider = host_provider or _ollama_host
        # URL ごとのホスト、(URL, 共有の経路へ落とすか) ごとの経路。毎回作り直すと
        # `FallbackProvider` の検査が呼び出しのたびに走るだけで、得るものが無い。
        self._hosts: dict[str, Provider] = {}
        self._routes: dict[tuple[str, bool], Provider] = {}

    @property
    def provider_name(self) -> str:
        return self._provider.name

    def _route(self, base_url: str | None, fallback_model: str | None) -> Provider:
        """この呼び出しを送るプロバイダ。

        - `base_url` が無ければ共有の経路（主系 → 従系）そのもの
        - あれば、そのホストを主系にする。`fallback_model` があれば、ホストが
          落ちたときだけ共有の経路へ `fallback_model` で回す（`FallbackProvider` が
          モデル名を差し替え、共有の経路の従系でも同じ名前で呼ぶ）
        - `fallback_model` が無ければ回さない。共有の経路に同じモデルがある保証は無い

        **学内と認められないホストは送る前に断る**（P7）。データ区分を問わない ──
        観点の採点に使うホストで、学習者のデータを運ぶために書かれる設定だからである。
        採点ワーカーはプロファイルを読んだ時点でも同じ規則で断っている
        （`aijudge_grader.worker`）ので、ここに来るのはそれを通らない呼び出し元だけである。
        """
        if base_url is None:
            return self._provider
        key = (base_url, fallback_model is not None)
        cached = self._routes.get(key)
        if cached is not None:
            return cached
        host = self._hosts.get(base_url)
        if host is None:
            host = self._host_provider(base_url)
            if not host.capabilities.local:
                raise PolicyViolation(
                    f"judge model host {base_url!r} is not a permitted local host "
                    f"(set AIJUDGE_LLM_LOCAL_DOMAINS); see design principle P7"
                )
            self._hosts[base_url] = host
        route: Provider = host
        if fallback_model is not None:
            try:
                route = FallbackProvider(host, self._provider)
            except ValueError as exc:
                # 共有の経路が学外。ホストが落ちた瞬間に学外へ流れる経路になる。
                raise PolicyViolation(str(exc)) from exc
        self._routes[key] = route
        return route

    def _check_policy(self, data_class: DataClass, provider: Provider | None = None) -> None:
        provider = provider or self._provider
        if data_class is DataClass.PERSONAL and not provider.capabilities.local:
            raise PolicyViolation(
                f"refusing to send learner data to non-local provider "
                f"{provider.name!r}; see design principle P7"
            )

    def _check_vision(self, images: tuple[str, ...], provider: Provider | None = None) -> None:
        """画像を読めない相手に画像を渡そうとしていないか。

        **呼ぶ前に落とす。** 渡してしまうと、モデルは画像を無視して本文だけで
        答えを作る ── 応答は返り、スキーマにも合い、内容だけが根拠のない
        作り話になる。運用機の主系は `gemma4:e4b`（vision なし）なので、
        画像を使う評価器の設定を間違えるとこれが起きる。
        """
        provider = provider or self._provider
        if images and not provider.capabilities.vision:
            raise CapabilityMismatch(
                f"provider {provider.name!r} cannot read images; "
                f"point the image path at a vision model "
                f"(AIJUDGE_LLM_VISION_BASE_URL / AIJUDGE_LLM_VISION_MODEL)"
            )

    def embed(
        self,
        texts: tuple[str, ...],
        *,
        model: str,
        data_class: DataClass,
        timeout_seconds: float = 120.0,
    ) -> tuple[tuple[float, ...], ...]:
        """文をベクトルにする。

        **生成と同じポリシーを通す**（P7）。埋め込みだからといって学習者の
        データを外部に出してよいことにはならない ── 埋め込みからは元の文が
        部分的に復元できる。

        埋め込みを持たないプロバイダは**はっきり断る。** 黙って空を返すと、
        「似た課題が 1 件も無い」と区別が付かない。
        """
        self._check_policy(data_class)
        provider = self._provider
        if not isinstance(provider, EmbeddingProvider):
            raise LlmError(
                f"provider {provider.name!r} does not produce embeddings; "
                "類似度の検査には埋め込みモデルが要ります"
            )
        response = provider.embed(
            EmbeddingRequest(texts=texts, model=model, timeout_seconds=timeout_seconds)
        )
        return response.vectors

    def complete_structured[TModel: BaseModel](
        self,
        prompt: PromptTemplate,
        schema: type[TModel],
        *,
        model: str,
        data_class: DataClass,
        temperature: float = 0.0,
        max_tokens: int = 1024,
        timeout_seconds: float = 120.0,
        images: tuple[str, ...] = (),
        repeat_penalty: float | None = None,
        fallback_model: str | None = None,
        num_ctx: int | None = None,
        base_url: str | None = None,
        **values: object,
    ) -> StructuredResult[TModel]:
        """スキーマに合う応答を得るまで、上限回数まで再試行する。

        `images` は base64 の PNG / JPEG。**利用者の発言に付く**（プロンプト
        テンプレートは文面だけを持ち、画像を知らない）。再試行で会話が伸びても
        画像は最初の発言に付いたままなので、送り直しにはならない。

        `fallback_model` は従系に落ちたときに呼ぶモデル（`FallbackProvider`）。
        重いモデルは主系と従系で置けるものが違う（2026-11-13・観点ごとの重さ）。
        `num_ctx` は文脈長。None なら送らない（サーバの既定のまま）。
        `base_url` は観点の重さが名指したホスト（`_route`）。None なら共有の経路。
        """
        provider = self._route(base_url, fallback_model)
        self._check_policy(data_class, provider)
        self._check_vision(images, provider)

        messages = list(prompt.render(**values))
        if images:
            # テンプレートが作る最後の発言＝利用者の発言に添える。
            messages[-1] = messages[-1].model_copy(update={"images": images})
        json_schema = schema.model_json_schema()
        prompt_tokens = completion_tokens = duration_ms = 0
        last_error = ""

        for attempt in range(1, self._max_attempts + 1):
            response = provider.complete(
                LlmRequest(
                    messages=tuple(messages),
                    model=model,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    json_schema=json_schema,
                    timeout_seconds=timeout_seconds,
                    repeat_penalty=repeat_penalty,
                    fallback_model=fallback_model,
                    num_ctx=num_ctx,
                )
            )
            prompt_tokens += response.usage.prompt_tokens
            completion_tokens += response.usage.completion_tokens
            duration_ms += response.usage.duration_ms

            if response.finish_reason in TRUNCATED_FINISH_REASONS:
                # **やり直さない。** 同じ予算では同じところで切れる。壊れた
                # 本文を会話に足すとプロンプトが伸び、次はより早く切れる
                # （`OutputTruncated` の説明）。
                raise OutputTruncated(
                    f"{provider.name}/{model} hit its output budget of "
                    f"{max_tokens} tokens before finishing; "
                    f"the answer is incomplete, not malformed"
                )

            try:
                value = schema.model_validate_json(extract_json(response.text))
            except (ValidationError, ValueError) as exc:
                last_error = str(exc)
                if attempt == self._max_attempts:
                    break
                # 誤りを具体的に伝えて直させる。やり直しを頼むだけでは直らない。
                messages.append(ChatMessage(role="assistant", content=response.text))
                messages.append(
                    ChatMessage(
                        role="user",
                        content=(
                            "その出力はスキーマに合いません。次のエラーを直し、"
                            "JSON オブジェクトだけを出力してください。\n"
                            f"エラー: {last_error[:1500]}\n"
                            f"スキーマ: {json.dumps(json_schema, ensure_ascii=False)}"
                        ),
                    )
                )
                continue

            return StructuredResult(
                value=value,
                model_id=response.model,
                prompt_id=prompt.id,
                provider=provider.name,
                attempts=attempt,
                usage=Usage(
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    duration_ms=duration_ms,
                ),
            )

        raise StructuredOutputError(
            f"{provider.name}/{model} did not produce output matching "
            f"{schema.__name__} in {self._max_attempts} attempts: {last_error[:500]}"
        )

    def sample_all[TModel: BaseModel](
        self,
        prompt: PromptTemplate,
        schema: type[TModel],
        *,
        model: str,
        data_class: DataClass,
        samples: int = 1,
        temperature: float = 0.0,
        **kwargs: object,
    ) -> list[StructuredResult[TModel]]:
        """同じ問いを複数回サンプリングし、**すべての応答**を返す。

        多数決を答え全体ではなく部分ごとに取りたい評価器のためにある
        （`checklist_ai_judge` は項目ごとに票を数える・2026-11-13）。
        引き方は `sample_structured` と同じ（1 回目は温度そのまま、2 回目以降は
        ばらつきを見るために上げる）。
        """
        if samples < 1:
            raise ValueError("samples must be at least 1")
        return [
            self.complete_structured(
                prompt,
                schema,
                model=model,
                data_class=data_class,
                # 1 回目は決定的に、2 回目以降はばらつきを見るために温度を上げる。
                temperature=temperature if index == 0 else max(temperature, 0.7),
                **kwargs,  # type: ignore[arg-type]
            )
            for index in range(samples)
        ]

    def sample_structured[TModel: BaseModel](
        self,
        prompt: PromptTemplate,
        schema: type[TModel],
        *,
        model: str,
        data_class: DataClass,
        samples: int = 1,
        temperature: float = 0.0,
        key: str,
        **kwargs: object,
    ) -> StructuredResult[TModel]:
        """同じ問いを複数回サンプリングし、多数決と一致度を返す（自己一貫性）。

        `key` は一致を判定する属性名（採点なら段階）。
        一致度をそのまま確信度に使い、割れたら人間のレビューに回す（P5）。
        温度 0 で 1 回だけ引いても「自信があるか」は分からないので、
        複数回引いてばらつきを見る。
        """
        results = self.sample_all(
            prompt,
            schema,
            model=model,
            data_class=data_class,
            samples=samples,
            temperature=temperature,
            **kwargs,
        )

        votes = Counter(getattr(result.value, key) for result in results)
        winner, count = votes.most_common(1)[0]
        chosen = next(result for result in results if getattr(result.value, key) == winner)

        return chosen.model_copy(
            update={
                "agreement": count / len(results),
                "samples": len(results),
                "attempts": sum(result.attempts for result in results),
                "usage": Usage(
                    prompt_tokens=sum(r.usage.prompt_tokens for r in results),
                    completion_tokens=sum(r.usage.completion_tokens for r in results),
                    duration_ms=sum(r.usage.duration_ms for r in results),
                ),
            }
        )


def votes_of(values: Sequence[object]) -> dict[object, int]:
    """テストと可視化のための小さなヘルパ。"""
    return dict(Counter(values))
