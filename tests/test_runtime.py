from datetime import datetime, timedelta, timezone

import pytest

from app.bots import MonteCarloBot
from app.game.runtime import (
    QUICK_PHRASE_COOLDOWN_SECONDS,
    QUICK_PHRASE_TTL_SECONDS,
    QUICK_PHRASES,
    GameError,
    RoomConfig,
    RoomRuntime,
)


def make_runtime() -> RoomRuntime:
    return RoomRuntime(
        RoomConfig(
            room_id=1,
            code="ABC123",
            name="Test",
            seat_count=6,
            small_blind=5,
            big_blind=10,
            buy_in=1000,
        )
    )


def seat_two_players(runtime: RoomRuntime) -> None:
    runtime.seat_player(1, "alice", 0)
    runtime.seat_player(2, "bob", 1)
    runtime.set_ready(1, True)
    runtime.set_ready(2, True)


def test_short_blind_auto_showdown():
    runtime = make_runtime()
    seat_two_players(runtime)
    runtime.players[1].stack = 4
    result = runtime.start_hand()
    assert result and result.reason == "showdown"
    assert sum(p.stack for p in runtime.players.values()) == 1004


def test_short_all_in_does_not_reopen_raising():
    runtime = make_runtime()
    seat_two_players(runtime)
    runtime.seat_player(3, "cara", 2)
    runtime.set_ready(3)
    runtime.players[1].stack = 15
    runtime.start_hand()
    runtime.submit_action(1, "call")
    runtime.submit_action(2, "all_in")
    runtime.submit_action(3, "call")
    assert {a["type"] for a in runtime.legal_actions_for_user(1)} == {"fold", "call"}


def test_short_big_blind_still_requires_full_call_until_heads_up():
    runtime = make_runtime()
    seat_two_players(runtime)
    runtime.seat_player(3, "cara", 2)
    runtime.set_ready(3)
    runtime.players[2].stack = 7
    runtime.start_hand()
    assert runtime.current_bet == 10
    runtime.submit_action(1, "fold")
    assert runtime.current_bet == 7
    assert {a["type"] for a in runtime.legal_actions_for_user(2)} == {"fold", "call"}
    assert runtime.submit_action(2, "call").reason == "showdown"


def test_cumulative_short_all_ins_reopen_raising():
    runtime = make_runtime()
    for seat, stack in enumerate([15, 20, 1000, 1000]):
        runtime.seat_player(seat + 1, str(seat), seat)
        runtime.players[seat].stack = stack
        runtime.set_ready(seat + 1)
    runtime.start_hand()
    runtime.submit_action(4, "call")
    runtime.submit_action(1, "all_in")
    runtime.submit_action(2, "all_in")
    runtime.submit_action(3, "call")
    runtime.submit_action(4, "raise", 30)
    assert runtime.current_bet == 30


def test_public_state_hides_other_players_hole_cards():
    runtime = make_runtime()
    seat_two_players(runtime)

    runtime.start_hand()

    alice_state = runtime.public_state(1)
    alice_seat = alice_state["players"][0]
    bob_seat = alice_state["players"][1]

    assert len(alice_seat["hole_cards"]) == 2
    assert bob_seat["hole_cards"] == ["XX", "XX"]


def test_quick_phrase_is_public_and_rate_limited():
    runtime = make_runtime()
    seat_two_players(runtime)
    runtime.start_hand()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    phrase = runtime.send_phrase(1, QUICK_PHRASES[0], now=now)
    public_state = runtime.public_state(2)
    phrase_payload = phrase.to_public()

    assert public_state["quick_phrases"] == list(QUICK_PHRASES)
    assert public_state["phrase_cooldown_seconds"] == QUICK_PHRASE_COOLDOWN_SECONDS
    assert phrase_payload["text"] == QUICK_PHRASES[0]
    assert phrase_payload["seat_index"] == 0
    assert phrase_payload["duration_ms"] == QUICK_PHRASE_TTL_SECONDS * 1000

    with pytest.raises(GameError, match="短语发送太快"):
        runtime.send_phrase(1, QUICK_PHRASES[1], now=now + timedelta(seconds=4))

    next_phrase = runtime.send_phrase(
        1,
        QUICK_PHRASES[1],
        now=now + timedelta(seconds=QUICK_PHRASE_COOLDOWN_SECONDS),
    )

    assert next_phrase.text == QUICK_PHRASES[1]


def test_quick_phrase_rejects_invalid_or_cardless_sender():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0)

    with pytest.raises(GameError, match="请选择预设短语"):
        runtime.send_phrase(1, "自定义短语")

    with pytest.raises(GameError, match="只有拿到手牌后"):
        runtime.send_phrase(1, QUICK_PHRASES[0])


def test_quick_phrase_is_not_persisted_in_public_state():
    runtime = make_runtime()
    seat_two_players(runtime)
    runtime.start_hand()
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)

    runtime.send_phrase(1, QUICK_PHRASES[0], now=now)

    assert "phrase" not in runtime.public_state(2)["players"][0]


def test_public_state_exposes_dealer_and_blind_seats():
    runtime = make_runtime()
    seat_two_players(runtime)

    runtime.start_hand()
    state = runtime.public_state(1)

    assert state["dealer_seat"] == 0
    assert state["small_blind_seat"] == 0
    assert state["big_blind_seat"] == 1


def test_all_ready_seated_players_receive_hole_cards():
    runtime = make_runtime()
    for index, username in enumerate(("alice", "bob", "cara", "drew")):
        runtime.seat_player(index + 1, username, index)
        runtime.set_ready(index + 1, True)

    runtime.start_hand()
    state = runtime.public_state(1)

    assert state["dealer_seat"] == 0
    assert state["small_blind_seat"] == 1
    assert state["big_blind_seat"] == 2
    assert all(seat["in_hand"] for seat in state["players"][:4])
    assert all(len(seat["hole_cards"]) == 2 for seat in state["players"][:4])


def test_big_blind_can_raise_when_action_checks_to_them_preflop():
    runtime = make_runtime()
    seat_two_players(runtime)

    runtime.start_hand()
    runtime.submit_action(1, "call")
    actions = runtime.public_state(2)["legal_actions"]

    assert runtime.current_turn_seat == 1
    assert [action["type"] for action in actions] == ["check", "raise", "all_in"]
    assert actions[1]["min"] == 20
    assert "bet" not in {action["type"] for action in actions}

    runtime.submit_action(2, "raise", 20)

    assert runtime.current_bet == 20
    assert runtime.players[1].current_bet == 20


def test_fold_awards_pot_and_finishes_hand():
    runtime = make_runtime()
    seat_two_players(runtime)

    runtime.start_hand()
    current_user_id = runtime.players[runtime.current_turn_seat].user_id
    runtime.submit_action(current_user_id, "fold")

    assert runtime.phase == "waiting"
    assert runtime.last_result is not None
    assert runtime.last_result.reason == "fold"
    assert runtime.last_result.pot == 10
    assert runtime.last_result.awards[0]["amount"] == 10
    assert runtime.last_result.refunds == [
        {"user_id": 2, "username": "bob", "seat_index": 1, "amount": 5}
    ]
    assert runtime.players[1].stack == 1005
    assert runtime.last_result.showdown_players == []


def test_short_stack_bot_odds_and_uncalled_showdown_refund():
    runtime = make_runtime()
    seat_two_players(runtime)
    runtime.players[0].stack = 100
    runtime.start_hand()
    runtime.players[0].hole_cards = ["As", "Ah"]
    runtime.players[1].hole_cards = ["2c", "3c"]
    runtime.deck = ["Ks", "8s", "9d", "6h", "4c"]
    runtime.submit_action(1, "call")
    runtime.submit_action(2, "check")
    runtime.submit_action(2, "all_in")
    observation = runtime.bot_observation_for_user(1)
    assert runtime.pot == 1010
    assert observation.pot == 110
    bot = MonteCarloBot()
    assert bot._act_postflop(0.28, observation, observation.legal_actions).action_type == "fold"
    result = runtime.submit_action(1, "call")
    assert result.pot == 200
    assert [(a["user_id"], a["amount"]) for a in result.awards] == [(1, 200)]
    assert result.to_public()["refunds"] == [
        {"user_id": 2, "username": "bob", "seat_index": 1, "amount": 900}
    ]
    assert [p.stack for p in runtime.players.values()] == [200, 900]


def test_bot_position_counts_pending_decisions_and_reopens_after_raise():
    runtime = make_runtime()
    for user in range(1, 7):
        runtime.seat_player(user, str(user), user - 1)
        runtime.set_ready(user)
    runtime.start_hand()
    for acted, user in enumerate([4, 5, 6, 1, 2, 3]):
        observation = runtime.bot_observation_for_user(user)
        assert observation.players_to_act == 5 - acted
        if user == 1:
            assert observation.position == "late"
        runtime.submit_action(user, "check" if user == 3 else "call")
    assert runtime.bot_observation_for_user(2).players_to_act == 5
    runtime.submit_action(2, "check")
    runtime.submit_action(3, "bet", 20)
    assert runtime.bot_observation_for_user(4).players_to_act == 4


def test_bot_pot_counts_folded_chips_and_caps_each_opponent():
    runtime = make_runtime()
    for user, stack in enumerate([50, 1000, 1000, 1000], 1):
        runtime.seat_player(user, str(user), user - 1)
        runtime.players[user - 1].stack = stack
        runtime.set_ready(user)
    runtime.start_hand()
    runtime.submit_action(4, "call")
    runtime.submit_action(1, "call")
    runtime.submit_action(2, "raise", 200)
    runtime.submit_action(3, "call")
    runtime.submit_action(4, "fold")
    observation = runtime.bot_observation_for_user(1)
    assert observation.pot == 10 + 50 + 50 + 10
    assert observation.players_to_act == 0
    result = runtime.submit_action(1, "call")
    assert result is None
    for _ in range(3):
        runtime.submit_action(2, "check")
        result = runtime.submit_action(3, "check")
    assert result.refunds == []
    assert sum(a["amount"] for a in result.awards) == result.pot == 460
    assert sum(p.stack for p in runtime.players.values()) == 3050


def test_rebuy_adds_room_scoped_player_marker():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0)
    runtime.players[0].stack = 0

    runtime.set_ready(1, True)

    assert runtime.players[0].stack == 1000
    assert runtime.rebuy_counts[1] == 1
    assert runtime.public_state(1)["players"][0]["rebuy_count"] == 1

    other_room = make_runtime()
    other_room.seat_player(1, "alice", 0)

    assert other_room.public_state(1)["players"][0]["rebuy_count"] == 0


def test_stack_survives_stand_and_reseat():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0)
    runtime.players[0].stack = 725

    runtime.stand_player(1)
    runtime.seat_player(1, "alice", 2)

    assert 0 not in runtime.players
    assert runtime.players[2].stack == 725
    assert runtime.public_state(1)["players"][2]["stack"] == 725


def test_stack_survives_direct_seat_change():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0)
    runtime.players[0].stack = 640

    runtime.seat_player(1, "alice", 3)

    assert 0 not in runtime.players
    assert runtime.players[3].stack == 640


def test_unready_viewer_cannot_start_ready_players_hand():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0)
    runtime.seat_player(2, "bob", 1)
    runtime.seat_player(3, "cara", 2)
    runtime.set_ready(2, True)
    runtime.set_ready(3, True)

    assert runtime.can_start_hand() is False
    assert runtime.public_state(1)["can_start"] is False
    assert runtime.public_state(2)["can_start"] is False


def test_showdown_side_pot_awards_are_settled():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0)
    runtime.seat_player(2, "bob", 1)
    runtime.seat_player(3, "cara", 2)
    for user_id in (1, 2, 3):
        runtime.set_ready(user_id, True)
    runtime.start_hand()

    runtime.phase = "river"
    runtime.community_cards = ["2c", "3d", "4h", "9s", "Td"]
    runtime.players[0].hole_cards = ["As", "Ah"]
    runtime.players[1].hole_cards = ["Ks", "Kh"]
    runtime.players[2].hole_cards = ["Qs", "Qh"]
    runtime.players[0].total_bet = 100
    runtime.players[1].total_bet = 50
    runtime.players[2].total_bet = 100
    runtime.players[0].stack = 900
    runtime.players[1].stack = 950
    runtime.players[2].stack = 900

    result = runtime._finish_showdown()

    assert result.pot == 250
    assert runtime.players[0].stack == 1150
    assert runtime.players[1].stack == 950
    assert runtime.players[2].stack == 900
    assert result.showdown_players == [
        {
            "user_id": 1,
            "username": "alice",
            "seat_index": 0,
            "hole_cards": ["As", "Ah"],
            "hand_rank": "一对",
        },
        {
            "user_id": 2,
            "username": "bob",
            "seat_index": 1,
            "hole_cards": ["Ks", "Kh"],
            "hand_rank": "一对",
        },
        {
            "user_id": 3,
            "username": "cara",
            "seat_index": 2,
            "hole_cards": ["Qs", "Qh"],
            "hand_rank": "一对",
        },
    ]
    assert result.to_public()["showdown_players"] == result.showdown_players


def test_seat_change_preserves_connected_status():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0, connected=True)

    runtime.seat_player(1, "alice", 3)

    assert runtime.players[3].connected is True


def test_showdown_odd_chip_goes_to_first_winner_left_of_dealer():
    runtime = make_runtime()
    runtime.seat_player(1, "alice", 0)
    runtime.seat_player(2, "bob", 2)
    runtime.seat_player(3, "cara", 4)
    for user_id in (1, 2, 3):
        runtime.set_ready(user_id, True)
    runtime.start_hand()

    runtime.dealer_seat = 2
    runtime.phase = "river"
    runtime.community_cards = ["As", "Ks", "Qs", "Js", "Ts"]
    runtime.players[0].hole_cards = ["2c", "3d"]
    runtime.players[2].folded = True
    runtime.players[4].hole_cards = ["4c", "5d"]
    runtime.players[0].total_bet = 50
    runtime.players[2].total_bet = 1
    runtime.players[4].total_bet = 50
    runtime.players[0].stack = 950
    runtime.players[2].stack = 999
    runtime.players[4].stack = 950

    result = runtime._finish_showdown()

    assert result.pot == 101
    assert runtime.players[4].stack == 1001
    assert runtime.players[0].stack == 1000
