from __future__ import annotations

import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import ceil

from app.game.cards import shuffled_deck
from app.game.evaluator import describe, evaluate
from app.game.models import BotObservation

WAITING = "waiting"
PREFLOP = "preflop"
FLOP = "flop"
TURN = "turn"
RIVER = "river"
BETTING_PHASES = {PREFLOP, FLOP, TURN, RIVER}
QUICK_PHRASES = (
    "我要收米了",
    "让你们赢！",
    "今天送米",
    "这把做慈善",
    "再看一张",
    "我听牌了",
)
QUICK_PHRASE_COOLDOWN_SECONDS = 5
QUICK_PHRASE_TTL_SECONDS = 4


class GameError(ValueError):
    pass


@dataclass(frozen=True)
class RoomConfig:
    room_id: int
    code: str
    name: str
    seat_count: int
    small_blind: int
    big_blind: int
    buy_in: int


@dataclass
class PlayerRuntime:
    user_id: int
    username: str
    seat_index: int
    player_type: str = "human"
    bot_strategy: str | None = None
    bot_variant: str | None = None
    stack: int = 0
    ready: bool = False
    connected: bool = False
    in_hand: bool = False
    folded: bool = False
    all_in: bool = False
    has_acted: bool = False
    current_bet: int = 0
    total_bet: int = 0
    hole_cards: list[str] = field(default_factory=list)

    def reset_for_hand(self) -> None:
        self.in_hand = True
        self.folded = False
        self.all_in = False
        self.has_acted = False
        self.current_bet = 0
        self.total_bet = 0
        self.hole_cards = []

    def commit(self, amount: int) -> int:
        actual = max(0, min(amount, self.stack))
        self.stack -= actual
        self.current_bet += actual
        self.total_bet += actual
        if self.stack == 0 and self.in_hand:
            self.all_in = True
        return actual


@dataclass(frozen=True)
class ActionEvent:
    sequence: int
    hand_number: int
    user_id: int | None
    seat_index: int | None
    phase: str
    action_type: str
    amount: int = 0
    payload: dict = field(default_factory=dict)

    def to_public(self) -> dict:
        return {
            "sequence": self.sequence,
            "hand_number": self.hand_number,
            "user_id": self.user_id,
            "seat_index": self.seat_index,
            "phase": self.phase,
            "action_type": self.action_type,
            "amount": self.amount,
            "payload": self.payload,
        }


@dataclass(frozen=True)
class PhraseEvent:
    user_id: int
    username: str
    seat_index: int
    text: str
    sent_at: datetime
    expires_at: datetime

    def to_public(self) -> dict:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "seat_index": self.seat_index,
            "text": self.text,
            "sent_at": self.sent_at.isoformat(),
            "expires_at": self.expires_at.isoformat(),
            "duration_ms": QUICK_PHRASE_TTL_SECONDS * 1000,
        }


@dataclass(frozen=True)
class HandResult:
    room_code: str
    hand_number: int
    reason: str
    pot: int
    community_cards: list[str]
    awards: list[dict]
    refunds: list[dict]
    showdown_hands: dict[str, list[str]]
    showdown_players: list[dict]
    summary: dict
    actions: list[ActionEvent]
    started_at: datetime
    ended_at: datetime

    def to_public(self) -> dict:
        return {
            "hand_number": self.hand_number,
            "reason": self.reason,
            "pot": self.pot,
            "community_cards": self.community_cards,
            "awards": self.awards,
            "refunds": self.refunds,
            "showdown_hands": self.showdown_hands,
            "showdown_players": self.showdown_players,
            "summary": self.summary,
        }


@dataclass
class RoomRuntime:
    config: RoomConfig
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    players: dict[int, PlayerRuntime] = field(default_factory=dict)
    phase: str = WAITING
    hand_number: int = 0
    dealer_seat: int | None = None
    small_blind_seat: int | None = None
    big_blind_seat: int | None = None
    current_turn_seat: int | None = None
    current_bet: int = 0
    min_raise: int = 0
    community_cards: list[str] = field(default_factory=list)
    deck: list[str] = field(default_factory=list)
    actions: list[ActionEvent] = field(default_factory=list)
    rebuy_counts: dict[int, int] = field(default_factory=dict)
    player_stacks: dict[int, int] = field(default_factory=dict)
    phrase_sent_at: dict[int, datetime] = field(default_factory=dict)
    last_result: HandResult | None = None
    hand_started_at: datetime | None = None
    next_bot_user_id: int = -1
    bot_loop_active: bool = False

    @property
    def code(self) -> str:
        return self.config.code

    @property
    def pot(self) -> int:
        return sum(player.total_bet for player in self.players.values())

    def seat_player(
        self,
        user_id: int,
        username: str,
        seat_index: int,
        player_type: str = "human",
        bot_strategy: str | None = None,
        bot_variant: str | None = None,
        connected: bool | None = None,
    ) -> None:
        if self.phase != WAITING:
            raise GameError("只能在两手牌之间入座。")
        if seat_index < 0 or seat_index >= self.config.seat_count:
            raise GameError("座位无效。")
        occupied = self.players.get(seat_index)
        if occupied is not None and occupied.user_id != user_id:
            raise GameError("该座位已被占用。")
        current_player = self._player_for_user(user_id)
        if current_player is not None:
            stack = current_player.stack
            ready = current_player.ready
            is_connected = current_player.connected if connected is None else connected
        elif occupied is not None:
            stack = occupied.stack
            ready = occupied.ready
            is_connected = occupied.connected if connected is None else connected
        else:
            stack = self.player_stacks.get(user_id, self.config.buy_in)
            ready = False
            is_connected = bool(connected)
        for existing_seat, player in list(self.players.items()):
            if player.user_id == user_id and existing_seat != seat_index:
                self._remember_player_stack(player)
                del self.players[existing_seat]
        self.player_stacks[user_id] = stack
        self.players[seat_index] = PlayerRuntime(
            user_id=user_id,
            username=username,
            seat_index=seat_index,
            player_type=player_type,
            bot_strategy=bot_strategy,
            bot_variant=bot_variant,
            stack=stack,
            ready=ready,
            connected=is_connected,
        )

    def add_bot(self, username: str, seat_index: int, bot_strategy: str, bot_variant: str) -> PlayerRuntime:
        while any(player.user_id == self.next_bot_user_id for player in self.players.values()):
            self.next_bot_user_id -= 1
        user_id = self.next_bot_user_id
        self.next_bot_user_id -= 1
        self.seat_player(
            user_id,
            username,
            seat_index,
            player_type="bot",
            bot_strategy=bot_strategy,
            bot_variant=bot_variant,
        )
        return self.players[seat_index]

    def sync_seated_player(
        self,
        user_id: int,
        username: str,
        seat_index: int,
        player_type: str = "human",
        bot_strategy: str | None = None,
        bot_variant: str | None = None,
    ) -> None:
        if seat_index < 0 or seat_index >= self.config.seat_count:
            return
        existing = self.players.get(seat_index)
        if existing is None:
            self.players[seat_index] = PlayerRuntime(
                user_id=user_id,
                username=username,
                seat_index=seat_index,
                player_type=player_type,
                bot_strategy=bot_strategy,
                bot_variant=bot_variant,
                stack=self.player_stacks.get(user_id, self.config.buy_in),
            )
        elif existing.user_id == user_id:
            existing.username = username
            existing.player_type = player_type
            existing.bot_strategy = bot_strategy
            existing.bot_variant = bot_variant
            self._remember_player_stack(existing)

    def stand_player(self, user_id: int) -> None:
        seat_index = self._seat_for_user(user_id)
        if seat_index is None:
            return
        player = self.players[seat_index]
        if self.phase != WAITING and player.in_hand:
            raise GameError("只能在两手牌之间离座。")
        self.unseat_player(seat_index)

    def unseat_player(self, seat_index: int) -> None:
        player = self.players.get(seat_index)
        if player is None:
            return
        self._remember_player_stack(player)
        del self.players[seat_index]

    def set_connected(self, user_id: int, connected: bool) -> bool:
        player = self._player_for_user(user_id)
        if player is None or player.connected == connected:
            return False
        player.connected = connected
        return True

    def set_ready(self, user_id: int, ready: bool = True) -> None:
        if self.phase != WAITING:
            raise GameError("只能在两手牌之间更改准备状态。")
        player = self._player_for_user(user_id)
        if player is None:
            raise GameError("请先入座再准备。")
        if ready and player.stack <= 0:
            player.stack = self.config.buy_in
            self.rebuy_counts[player.user_id] = self.rebuy_counts.get(player.user_id, 0) + 1
        self._remember_player_stack(player)
        player.ready = ready

    def start_hand(self) -> HandResult | None:
        if self.phase != WAITING:
            raise GameError("当前手牌尚未结束。")
        active_seats = [seat for seat, player in sorted(self.players.items()) if player.stack > 0]
        if len(active_seats) < 2:
            raise GameError("至少需要两名有筹码的入座玩家。")
        unready_seats = [seat for seat in active_seats if not self.players[seat].ready]
        if unready_seats:
            raise GameError("所有有筹码的入座玩家都准备后才能开始。")

        self.hand_number += 1
        self.phase = PREFLOP
        self.current_turn_seat = None
        self.current_bet = 0
        self.min_raise = self.config.big_blind
        self.community_cards = []
        self.deck = shuffled_deck()
        self.actions = []
        self.last_result = None
        self.small_blind_seat = None
        self.big_blind_seat = None
        self.hand_started_at = datetime.now(timezone.utc)

        for seat in active_seats:
            self.players[seat].reset_for_hand()

        self.dealer_seat = self._next_seat_after(
            self.dealer_seat if self.dealer_seat is not None else active_seats[-1],
            lambda seat: seat in active_seats,
        )
        if self.dealer_seat is None:
            raise GameError("无法分配庄位。")

        small_blind_seat = (
            self.dealer_seat
            if len(active_seats) == 2
            else self._next_seat_after(self.dealer_seat, lambda seat: seat in active_seats)
        )
        big_blind_seat = self._next_seat_after(small_blind_seat, lambda seat: seat in active_seats)
        if small_blind_seat is None or big_blind_seat is None:
            raise GameError("无法分配盲注位置。")
        self.small_blind_seat = small_blind_seat
        self.big_blind_seat = big_blind_seat

        for _round in range(2):
            for seat in self._ordered_from(small_blind_seat, active_seats):
                self.players[seat].hole_cards.append(self.deck.pop())
        for seat in active_seats:
            player = self.players[seat]
            if not player.in_hand or len(player.hole_cards) != 2:
                raise GameError("发牌状态异常，请重新开始本手。")

        self._post_blind(small_blind_seat, "small_blind", self.config.small_blind)
        self._post_blind(big_blind_seat, "big_blind", self.config.big_blind)
        self.current_bet = self.config.big_blind
        self.current_turn_seat = self._next_actor_after(big_blind_seat)
        if self._betting_round_complete():
            return self._advance_streets_until_action_or_finish()
        return None

    def legal_actions_for_user(self, user_id: int) -> list[dict]:
        player = self._player_for_user(user_id)
        if player is None or self.phase not in BETTING_PHASES or self.current_turn_seat != player.seat_index:
            return []

        to_call = max(0, self.current_bet - player.current_bet)
        max_total = player.current_bet + player.stack
        # Several short all-ins can cumulatively reopen betting.
        can_raise = (not player.has_acted or to_call >= self.min_raise) and any(
            other is not player and self._can_act(other) for other in self.players.values()
        )
        actions: list[dict] = []
        if to_call > 0:
            actions.append({"type": "fold", "amount": 0})
            actions.append({"type": "call", "amount": min(to_call, player.stack), "to_call": to_call})
            if can_raise and max_total > self.current_bet:
                min_total = self.current_bet + self.min_raise
                if max_total >= min_total:
                    actions.append({"type": "raise", "min": min_total, "max": max_total})
            if can_raise or max_total <= self.current_bet:
                actions.append({"type": "all_in", "amount": max_total})
            return actions

        actions.append({"type": "check", "amount": 0})
        if self.current_bet > 0:
            min_total = self.current_bet + self.min_raise
            if max_total >= min_total:
                actions.append({"type": "raise", "min": min_total, "max": max_total})
        elif player.stack >= self.config.big_blind:
            actions.append({"type": "bet", "min": self.config.big_blind, "max": max_total})
        if player.stack > 0:
            actions.append({"type": "all_in", "amount": max_total})
        return actions

    def submit_action(self, user_id: int, action_type: str, amount: int = 0) -> HandResult | None:
        player = self._player_for_user(user_id)
        if player is None or player.seat_index != self.current_turn_seat:
            raise GameError("还没轮到你行动。")
        legal_types = {action["type"] for action in self.legal_actions_for_user(user_id)}
        if action_type not in legal_types:
            raise GameError("当前动作不合法。")

        old_current_bet = self.current_bet
        committed = 0
        target_total = 0
        to_call = max(0, self.current_bet - player.current_bet)

        if action_type == "fold":
            player.folded = True
        elif action_type == "check":
            if to_call:
                raise GameError("面对下注时不能过牌。")
        elif action_type == "call":
            committed = player.commit(to_call)
        elif action_type == "bet":
            if self.current_bet != 0:
                raise GameError("已有下注时请使用加注。")
            target_total = int(amount)
            if target_total < self.config.big_blind:
                raise GameError("下注低于最低额度。")
            if target_total > player.current_bet + player.stack:
                raise GameError("下注超过可用筹码。")
            committed = player.commit(target_total - player.current_bet)
            self.current_bet = player.current_bet
            self.min_raise = max(self.config.big_blind, self.current_bet)
        elif action_type == "raise":
            target_total = int(amount)
            min_total = self.current_bet + self.min_raise
            if target_total < min_total:
                raise GameError("加注低于最低额度。")
            if target_total > player.current_bet + player.stack:
                raise GameError("加注超过可用筹码。")
            committed = player.commit(target_total - player.current_bet)
            self.current_bet = player.current_bet
            self.min_raise = max(self.min_raise, self.current_bet - old_current_bet)
        elif action_type == "all_in":
            committed = player.commit(player.stack)
            if player.current_bet > self.current_bet:
                self.current_bet = player.current_bet
                raise_size = self.current_bet - old_current_bet
                if raise_size >= self.min_raise:
                    self.min_raise = raise_size

        player.has_acted = True
        self._record_action(player.user_id, player.seat_index, action_type, committed or target_total, {"target": target_total})
        return self._advance_after_player_action(player.seat_index)

    def send_phrase(self, user_id: int, text: str, now: datetime | None = None) -> PhraseEvent:
        now = now or datetime.now(timezone.utc)
        phrase = str(text).strip()
        if phrase not in QUICK_PHRASES:
            raise GameError("请选择预设短语。")

        player = self._player_for_user(user_id)
        if player is None:
            raise GameError("请先入座再发送短语。")
        if not player.in_hand or not player.hole_cards:
            raise GameError("只有拿到手牌后才能发送短语。")

        last_sent_at = self.phrase_sent_at.get(user_id)
        if last_sent_at is not None:
            elapsed = (now - last_sent_at).total_seconds()
            remaining = QUICK_PHRASE_COOLDOWN_SECONDS - elapsed
            if remaining > 0:
                raise GameError(f"短语发送太快，请 {ceil(remaining)} 秒后再试。")

        event = PhraseEvent(
            user_id=player.user_id,
            username=player.username,
            seat_index=player.seat_index,
            text=phrase,
            sent_at=now,
            expires_at=now + timedelta(seconds=QUICK_PHRASE_TTL_SECONDS),
        )
        self.phrase_sent_at[player.user_id] = now
        return event

    def public_state(self, viewer_user_id: int | None = None) -> dict:
        seats = []
        for seat_index in range(self.config.seat_count):
            player = self.players.get(seat_index)
            if player is None:
                seats.append({"seat_index": seat_index, "occupied": False})
                continue
            hole_cards: list[str] = []
            if player.in_hand and player.hole_cards:
                hole_cards = player.hole_cards if player.user_id == viewer_user_id else ["XX", "XX"]
            seats.append(
                {
                    "seat_index": seat_index,
                    "occupied": True,
                    "user_id": player.user_id,
                    "username": player.username,
                    "player_type": player.player_type,
                    "bot_strategy": player.bot_strategy,
                    "bot_variant": player.bot_variant,
                    "stack": player.stack,
                    "rebuy_count": self.rebuy_counts.get(player.user_id, 0),
                    "ready": player.ready,
                    "connected": player.connected,
                    "in_hand": player.in_hand,
                    "folded": player.folded,
                    "all_in": player.all_in,
                    "current_bet": player.current_bet,
                    "total_bet": player.total_bet,
                    "hole_cards": hole_cards,
                }
            )
        return {
            "room": {
                "id": self.config.room_id,
                "code": self.config.code,
                "name": self.config.name,
                "seat_count": self.config.seat_count,
                "small_blind": self.config.small_blind,
                "big_blind": self.config.big_blind,
                "buy_in": self.config.buy_in,
            },
            "phase": self.phase,
            "hand_number": self.hand_number,
            "dealer_seat": self.dealer_seat,
            "small_blind_seat": self.small_blind_seat,
            "big_blind_seat": self.big_blind_seat,
            "current_turn_seat": self.current_turn_seat,
            "current_bet": self.current_bet,
            "pot": self.pot,
            "community_cards": self.community_cards,
            "players": seats,
            "legal_actions": self.legal_actions_for_user(viewer_user_id) if viewer_user_id else [],
            "can_start": self.can_start_hand(viewer_user_id),
            "last_result": self.last_result.to_public() if self.last_result else None,
            "actions": [event.to_public() for event in self.actions[-20:]],
            "quick_phrases": list(QUICK_PHRASES),
            "phrase_cooldown_seconds": QUICK_PHRASE_COOLDOWN_SECONDS,
            "viewer_user_id": viewer_user_id,
        }

    def bot_observation_for_user(self, user_id: int) -> BotObservation:
        player = self._player_for_user(user_id)
        if player is None:
            raise GameError("机器人不在牌桌中。")
        if self.phase not in BETTING_PHASES or player.seat_index != self.current_turn_seat:
            raise GameError("当前没有轮到机器人行动。")
        legal_actions = self.legal_actions_for_user(user_id)
        opponent_count = len(
            [
                opponent
                for opponent in self.players.values()
                if opponent.in_hand and not opponent.folded and opponent.user_id != user_id
            ]
        )
        active_seat_count = len([opponent for opponent in self.players.values() if opponent.in_hand and not opponent.folded])
        players_to_act = sum(
            1 for other in self.players.values()
            if other is not player and self._can_act(other)
            and (not other.has_acted or other.current_bet < self.current_bet)
        )
        # Include folded chips, but exclude side pots beyond this player's reach.
        cap = player.total_bet + player.stack
        eligible_pot = sum(min(other.total_bet, cap) for other in self.players.values())
        return BotObservation(
            room_code=self.config.code,
            hand_number=self.hand_number,
            phase=self.phase,
            seat_index=player.seat_index,
            hole_cards=list(player.hole_cards),
            community_cards=list(self.community_cards),
            pot=eligible_pot,
            stack=player.stack,
            current_bet=player.current_bet,
            legal_actions=legal_actions,
            action_history=[event.to_public() for event in self.actions[-20:]],
            opponent_count=max(1, opponent_count),
            active_seat_count=max(1, active_seat_count),
            players_to_act=players_to_act,
            position=self._position_label(active_seat_count, players_to_act),
        )

    def can_start_hand(self, viewer_user_id: int | None = None) -> bool:
        active_seats = [seat for seat, player in self.players.items() if player.stack > 0]
        if self.phase != WAITING or len(active_seats) < 2:
            return False
        if any(not self.players[seat].ready for seat in active_seats):
            return False
        if viewer_user_id is None:
            return True
        viewer = self._player_for_user(viewer_user_id)
        return viewer is not None and viewer.ready and viewer.stack > 0

    def _post_blind(self, seat_index: int, action_type: str, blind: int) -> None:
        player = self.players[seat_index]
        posted = player.commit(blind)
        self._record_action(player.user_id, seat_index, action_type, posted, {"blind": blind})

    def _advance_after_player_action(self, actor_seat: int) -> HandResult | None:
        if len(self._nonfolded_players()) == 1:
            return self._finish_by_fold()
        if self._betting_round_complete():
            return self._advance_streets_until_action_or_finish()
        self.current_turn_seat = self._next_actor_after(actor_seat)
        return None

    def _advance_streets_until_action_or_finish(self) -> HandResult | None:
        while True:
            if len(self._nonfolded_players()) == 1:
                return self._finish_by_fold()
            if self.phase == RIVER:
                return self._finish_showdown()
            self._begin_next_street()
            actors = [seat for seat, player in self.players.items() if self._can_act(player)]
            if len(actors) <= 1:
                continue
            self.current_turn_seat = self._next_seat_after(self.dealer_seat, lambda seat: seat in actors)
            return None

    def _begin_next_street(self) -> None:
        if self.phase == PREFLOP:
            self.phase = FLOP
            self.community_cards.extend([self.deck.pop(), self.deck.pop(), self.deck.pop()])
        elif self.phase == FLOP:
            self.phase = TURN
            self.community_cards.append(self.deck.pop())
        elif self.phase == TURN:
            self.phase = RIVER
            self.community_cards.append(self.deck.pop())
        for player in self.players.values():
            if player.in_hand:
                player.current_bet = 0
                player.has_acted = False
        self.current_bet = 0
        self.min_raise = self.config.big_blind
        self.current_turn_seat = None
        self._record_action(None, None, f"deal_{self.phase}", 0, {"community_cards": list(self.community_cards)})

    def _betting_round_complete(self) -> bool:
        actors = [player for player in self.players.values() if self._can_act(player)]
        if not actors:
            return True
        if len(actors) == 1:
            # No side betting is possible. Only an outstanding call needs a decision.
            self.current_bet = max(p.current_bet for p in self._nonfolded_players())
            return actors[0].current_bet == self.current_bet
        return all(player.has_acted and player.current_bet == self.current_bet for player in actors)

    def _refund_uncalled(self) -> list[dict]:
        # Folded contributions also count when determining the matched amount.
        contributors = sorted(self.players.values(), key=lambda p: p.total_bet, reverse=True)
        leader = contributors[0]
        amount = leader.total_bet - contributors[1].total_bet
        if not amount:
            return []
        leader.total_bet -= amount
        leader.stack += amount
        return [{
            "user_id": leader.user_id,
            "username": leader.username,
            "seat_index": leader.seat_index,
            "amount": amount,
        }]

    def _finish_by_fold(self) -> HandResult:
        refunds = self._refund_uncalled()
        winner = self._nonfolded_players()[0]
        pot = self.pot
        winner.stack += pot
        awards = [
            {
                "user_id": winner.user_id,
                "username": winner.username,
                "seat_index": winner.seat_index,
                "amount": pot,
                "hand_rank": "无人争夺",
            }
        ]
        return self._complete_hand("fold", pot, awards, refunds, {}, [])

    def _finish_showdown(self) -> HandResult:
        refunds = self._refund_uncalled()
        values = {
            player.seat_index: evaluate(player.hole_cards + self.community_cards)
            for player in self._nonfolded_players()
        }
        contributions = {
            seat: player.total_bet
            for seat, player in self.players.items()
            if player.in_hand and player.total_bet > 0
        }
        awards_by_seat: dict[int, int] = defaultdict(int)
        previous = 0
        for level in sorted(set(contributions.values())):
            participants = [seat for seat, total in contributions.items() if total >= level]
            side_pot = (level - previous) * len(participants)
            eligible = [seat for seat in participants if seat in values]
            if eligible:
                best = max(values[seat] for seat in eligible)
                tied_winners = [seat for seat in eligible if values[seat] == best]
                start_seat = (
                    (self.dealer_seat + 1) % self.config.seat_count
                    if self.dealer_seat is not None
                    else 0
                )
                winners = self._ordered_from(start_seat, tied_winners)
                share = side_pot // len(winners)
                remainder = side_pot % len(winners)
                for winner_seat in winners:
                    awards_by_seat[winner_seat] += share + (1 if remainder > 0 else 0)
                    remainder -= 1 if remainder > 0 else 0
            previous = level

        awards = []
        for seat, amount in sorted(awards_by_seat.items()):
            player = self.players[seat]
            player.stack += amount
            value = values[seat]
            awards.append(
                {
                    "user_id": player.user_id,
                    "username": player.username,
                    "seat_index": seat,
                    "amount": amount,
                    "hand_rank": describe(value),
                }
            )
        showdown_hands = {
            str(player.user_id): list(player.hole_cards)
            for player in self._nonfolded_players()
        }
        showdown_players = [
            {
                "user_id": player.user_id,
                "username": player.username,
                "seat_index": player.seat_index,
                "hole_cards": list(player.hole_cards),
                "hand_rank": describe(values[player.seat_index]),
            }
            for player in sorted(self._nonfolded_players(), key=lambda item: item.seat_index)
        ]
        return self._complete_hand("showdown", self.pot, awards, refunds, showdown_hands, showdown_players)

    def _complete_hand(
        self,
        reason: str,
        pot: int,
        awards: list[dict],
        refunds: list[dict],
        showdown_hands: dict[str, list[str]],
        showdown_players: list[dict],
    ) -> HandResult:
        ended_at = datetime.now(timezone.utc)
        result = HandResult(
            room_code=self.config.code,
            hand_number=self.hand_number,
            reason=reason,
            pot=pot,
            community_cards=list(self.community_cards),
            awards=awards,
            refunds=refunds,
            showdown_hands=showdown_hands,
            showdown_players=showdown_players,
            summary={
                "dealer_seat": self.dealer_seat,
                "small_blind_seat": self.small_blind_seat,
                "big_blind_seat": self.big_blind_seat,
                "small_blind": self.config.small_blind,
                "big_blind": self.config.big_blind,
                "showdown_players": showdown_players,
            },
            actions=list(self.actions),
            started_at=self.hand_started_at or ended_at,
            ended_at=ended_at,
        )
        self.last_result = result
        self.phase = WAITING
        self.current_turn_seat = None
        self.small_blind_seat = None
        self.big_blind_seat = None
        self.current_bet = 0
        self.min_raise = self.config.big_blind
        for player in self.players.values():
            if player.in_hand:
                player.ready = False
            player.in_hand = False
            player.folded = False
            player.all_in = False
            player.has_acted = False
            player.current_bet = 0
            player.total_bet = 0
            player.hole_cards = []
        return result

    def _record_action(
        self,
        user_id: int | None,
        seat_index: int | None,
        action_type: str,
        amount: int = 0,
        payload: dict | None = None,
    ) -> None:
        self.actions.append(
            ActionEvent(
                sequence=len(self.actions) + 1,
                hand_number=self.hand_number,
                user_id=user_id,
                seat_index=seat_index,
                phase=self.phase,
                action_type=action_type,
                amount=amount,
                payload=payload or {},
            )
        )

    def _ready_seats(self) -> list[int]:
        return [seat for seat, player in self.players.items() if player.ready and player.stack > 0]

    def _nonfolded_players(self) -> list[PlayerRuntime]:
        return [player for player in self.players.values() if player.in_hand and not player.folded]

    def _can_act(self, player: PlayerRuntime) -> bool:
        return player.in_hand and not player.folded and not player.all_in

    def _remember_player_stack(self, player: PlayerRuntime) -> None:
        self.player_stacks[player.user_id] = player.stack

    def _player_for_user(self, user_id: int | None) -> PlayerRuntime | None:
        for player in self.players.values():
            if player.user_id == user_id:
                return player
        return None

    def _seat_for_user(self, user_id: int) -> int | None:
        for seat, player in self.players.items():
            if player.user_id == user_id:
                return seat
        return None

    def _next_actor_after(self, seat_index: int | None) -> int | None:
        return self._next_seat_after(seat_index, lambda seat: self._can_act(self.players[seat]))

    def _next_seat_after(self, seat_index: int | None, predicate) -> int | None:
        start = -1 if seat_index is None else seat_index
        for offset in range(1, self.config.seat_count + 1):
            candidate = (start + offset) % self.config.seat_count
            if candidate in self.players and predicate(candidate):
                return candidate
        return None

    def _position_label(self, active_seat_count: int, players_to_act: int) -> str:
        if active_seat_count <= 2:
            return "heads_up"
        if players_to_act <= 1 or (self.phase == PREFLOP and self.dealer_seat == self.current_turn_seat):
            return "late"
        if players_to_act >= max(2, active_seat_count - 2):
            return "early"
        return "middle"

    def _ordered_from(self, start_seat: int, seats: list[int]) -> list[int]:
        seat_set = set(seats)
        ordered = []
        for offset in range(self.config.seat_count):
            candidate = (start_seat + offset) % self.config.seat_count
            if candidate in seat_set:
                ordered.append(candidate)
        return ordered
