from __future__ import annotations

import logging

import pytest

from src.usecases.generate_and_notify import GenerateAndNotifyUseCase


class _FakeRepository:
    def __init__(self, rows: list[dict[str, object]]) -> None:
        self._rows = rows
        self.fetch_calls: list[tuple[str, int]] = []
        self.saved_payloads: list[dict[str, object]] = []

    def fetch_recent_history_rows(self, lottery_type: str, limit: int) -> list[dict[str, object]]:
        self.fetch_calls.append((lottery_type, limit))
        return self._rows[:limit]

    def save_prediction_run(self, payload: dict[str, object]) -> None:
        self.saved_payloads.append(payload)


class _FakeLineClient:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    def push_message(self, to_user_id: str, message_text: str) -> None:
        self.messages.append((to_user_id, message_text))


def _history_rows_loto6() -> list[dict[str, object]]:
    return [
        {"draw_no": 1005, "n1": 1, "n2": 2, "n3": 3, "n4": 4, "n5": 5, "n6": 6},
        {"draw_no": 1004, "n1": 7, "n2": 8, "n3": 9, "n4": 10, "n5": 11, "n6": 12},
        {"draw_no": 1003, "n1": 13, "n2": 14, "n3": 15, "n4": 16, "n5": 17, "n6": 18},
        {"draw_no": 1002, "n1": 19, "n2": 20, "n3": 21, "n4": 22, "n5": 23, "n6": 24},
        {"draw_no": 1001, "n1": 25, "n2": 26, "n3": 27, "n4": 28, "n5": 29, "n6": 30},
    ]


def _history_rows_loto7() -> list[dict[str, object]]:
    return [
        {
            "draw_no": 679 - index,
            "n1": 1,
            "n2": 2,
            "n3": 3,
            "n4": 4,
            "n5": 5,
            "n6": 6,
            "n7": 7,
            "b1": 8,
            "b2": 9,
        }
        for index in range(120)
    ]


def _fake_predictions(
    *,
    number_scores,
    lottery_type,
    prediction_count,
    rng=None,
    seed=None,
    strategy="mixed",
    bonus_scores=None,
    history=None,
    target_draw=0,
    history_limit=0,
):
    del number_scores, lottery_type, rng, seed, strategy, bonus_scores, history, target_draw, history_limit
    return [[1, 2, 3, 4, 5, 6] for _ in range(prediction_count)]


def test_execute_defaults_loto7_line_predictions_to_disjoint_ev_v1(monkeypatch) -> None:
    repo = _FakeRepository(_history_rows_loto7())
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))
    captured: dict[str, object] = {}

    def fake_loto7_predictions(**kwargs):
        captured.update(kwargs)
        return [[1, 2, 3, 4, 5, 6, 32] for _ in range(kwargs["prediction_count"])]

    monkeypatch.setattr("src.usecases.generate_and_notify.generate_predictions", fake_loto7_predictions)

    result = usecase.execute(
        lottery_type="loto7",
        history_limit=100,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-loto7",
    )

    assert captured["strategy"] == "disjoint_ev_v1"
    assert captured["target_draw"] == 680
    assert captured["history_limit"] == 100
    assert captured["seed"] == 680
    assert result["strategy"] == "disjoint_ev_v1"
    assert repo.saved_payloads[0]["strategy"] == "disjoint_ev_v1"
    assert "戦略: disjoint_ev_v1" in line_client.messages[0][1]


def test_execute_defaults_loto6_line_predictions_to_disjoint_ev_v1(monkeypatch) -> None:
    repo = _FakeRepository(_history_rows_loto6())
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))
    captured: dict[str, object] = {}

    def fake_loto6_predictions(**kwargs):
        captured.update(kwargs)
        return [[1, 2, 3, 4, 5, 36] for _ in range(kwargs["prediction_count"])]

    monkeypatch.setattr("src.usecases.generate_and_notify.generate_predictions", fake_loto6_predictions)

    result = usecase.execute(
        lottery_type="loto6",
        history_limit=5,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-loto6",
    )

    assert captured["strategy"] == "disjoint_ev_v1"
    assert captured["target_draw"] == 1006
    assert captured["history_limit"] == 5
    assert captured["seed"] == 1006
    assert result["strategy"] == "disjoint_ev_v1"
    assert repo.saved_payloads[0]["strategy"] == "disjoint_ev_v1"
    assert "disjoint_ev_v1" in line_client.messages[0][1]


def test_execute_respects_explicit_legacy_strategy_override(monkeypatch) -> None:
    repo = _FakeRepository(_history_rows_loto7())
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))
    captured: dict[str, object] = {}

    def fake_predictions(**kwargs):
        captured.update(kwargs)
        return [[1, 2, 3, 4, 5, 6, 7] for _ in range(kwargs["prediction_count"])]

    monkeypatch.setattr("src.usecases.generate_and_notify.generate_predictions", fake_predictions)

    result = usecase.execute(
        lottery_type="loto7",
        history_limit=100,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-legacy",
        strategy="mixed_v2",
    )

    assert captured["strategy"] == "mixed_v2"
    assert result["strategy"] == "mixed_v2"


def test_execute_generates_predictions_sends_line_and_saves_run(monkeypatch) -> None:
    # このテストは UseCase のオーケストレーション責務を検証する。
    # prediction_runs のスキーマ変換詳細(1口1行への展開)は repository 側テストで担保する。
    repo = _FakeRepository(_history_rows_loto6())
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))

    monkeypatch.setattr("src.usecases.generate_and_notify.generate_predictions", _fake_predictions)

    result = usecase.execute(
        lottery_type="loto6",
        history_limit=5,
        prediction_count=5,
        line_user_id="user-1",
        notify_enabled=True,
        execution_id="exec-1",
    )

    assert repo.fetch_calls == [("loto6", 5)]
    assert result["prediction_count"] == 5
    assert result["latest_draw_no"] == 1006
    assert len(line_client.messages) == 1
    assert line_client.messages[0][0] == "user-1"
    assert "LOTO6 予想" in line_client.messages[0][1]
    assert "回号: 第1006回" in line_client.messages[0][1]
    payload = repo.saved_payloads[0]
    assert payload["execution_id"] == "exec-1"
    assert payload["predictions"] == [[1, 2, 3, 4, 5, 6]] * 5
    assert payload["prediction_count"] == 5
    assert payload["status"] == "SUCCESS"


def test_execute_skips_line_send_in_local_dry_run(monkeypatch) -> None:
    repo = _FakeRepository(_history_rows_loto6())
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))

    monkeypatch.setattr("src.usecases.generate_and_notify.generate_predictions", _fake_predictions)

    result = usecase.execute(
        lottery_type="loto6",
        history_limit=5,
        prediction_count=5,
        line_user_id="",
        notify_enabled=False,
        execution_id="exec-2",
    )

    assert repo.fetch_calls == [("loto6", 5)]
    assert result["prediction_count"] == 5
    assert result["latest_draw_no"] == 1006
    assert line_client.messages == []
    payload = repo.saved_payloads[0]
    assert payload["execution_id"] == "exec-2"
    assert payload["predictions"] == [[1, 2, 3, 4, 5, 6]] * 5
    assert payload["prediction_count"] == 5
    assert payload["status"] == "DRY_RUN"


def test_execute_raises_for_no_history() -> None:
    repo = _FakeRepository([])
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))

    with pytest.raises(ValueError, match="no history found"):
        usecase.execute(
            lottery_type="loto6",
            history_limit=5,
            prediction_count=5,
            line_user_id="user-1",
            notify_enabled=True,
            execution_id="exec-3",
        )
    assert repo.saved_payloads == []


def test_execute_raises_for_invalid_prediction_count() -> None:
    repo = _FakeRepository(_history_rows_loto6())
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))

    with pytest.raises(ValueError, match="prediction_count"):
        usecase.execute(
            lottery_type="loto6",
            history_limit=5,
            prediction_count=0,
            line_user_id="user-1",
            notify_enabled=True,
            execution_id="exec-4",
        )
    assert repo.saved_payloads == []


def test_execute_raises_for_invalid_history_limit() -> None:
    repo = _FakeRepository(_history_rows_loto6())
    line_client = _FakeLineClient()
    usecase = GenerateAndNotifyUseCase(repository=repo, line_client=line_client, logger=logging.getLogger(__name__))

    with pytest.raises(ValueError, match="history_limit"):
        usecase.execute(
            lottery_type="loto6",
            history_limit=0,
            prediction_count=5,
            line_user_id="user-1",
            notify_enabled=True,
            execution_id="exec-5",
        )
    assert repo.saved_payloads == []
