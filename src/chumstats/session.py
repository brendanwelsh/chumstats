"""Match-level aggregator and session tracker.

The aggregator consumes a stream of parsed events and emits exactly one
MatchSummary per finished match (i.e. when MatchEnded fires AFTER at least
one goal-or-stat event - aborted matches that never got a MatchEnded are
discarded). The session tracker keeps running W/L + streak + totals across
finished matches in the current process run.

Design notes:
- Match boundary detection: MatchCreated -> ... -> (MatchEnded?) -> MatchDestroyed.
  We start a new match aggregator on MatchCreated and finalize on MatchEnded.
  MatchDestroyed without a preceding MatchEnded = aborted; we discard.
- "You" identification: by default we pick the player whose primary_id is
  not "Unknown|0|0" (bot) and matches a configured self_name OR a configured
  self_primary_id. If neither is given we guess: the first non-bot player.
"""

from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Iterable

from .models import (
    BallHit,
    CrossbarHit,
    GoalScored,
    MatchEnded,
    MatchLifecycle,
    PlayerState,
    StatfeedEvent,
    UpdateState,
)

# Bump whenever aggregation logic changes in a way that alters derived stats.
# Stamped onto every match (matches.parser_version) so a future reprocess pass
# can tell which matches predate a fix and need re-deriving from raw_events.
# v3: goal-replay ticks/statfeed/crossbar excluded, event-time timestamps in
#     offline re-aggregation, deterministic offline ids, guid-reuse dedupe.
# v4: a tick without Boost is an empty tank (it was skipped, so near-empty time
#     read about a third of the truth); no win for a game left before the end.
AGGREGATOR_VERSION = 4
EMPTY_TANK_VERSION = 4  # near-empty time is only right from this version on

# The Stats API "Speed" field is in km/h (verified against real tick payloads:
# it tops out at 82.8 km/h, which is 2300 uu/s -- the in-game max car speed).
# Supersonic in RL is 2200 uu/s = 79.2 km/h, so that is the supersonic-time
# threshold on this field.
SUPERSONIC_THRESHOLD = 79.2


# --- value objects ----------------------------------------------------------

@dataclass
class PlayerLine:
    name: str
    primary_id: str
    team_num: int
    goals: int = 0
    shots: int = 0
    assists: int = 0
    saves: int = 0
    demos: int = 0
    touches: int = 0
    score: int = 0
    is_bot: bool = False
    platform: str = "Unknown"

    # Derived from tick state across the match.
    ticks_on_wall: int = 0
    ticks_on_ground: int = 0
    ticks_in_air: int = 0
    ticks_boosting: int = 0
    ticks_total: int = 0
    speed_sum: float = 0.0
    speed_max: float = 0.0
    ticks_supersonic: int = 0
    boost_used: float = 0.0           # sum of negative boost deltas
    ticks_zero_boost: int = 0
    ticks_full_boost: int = 0

    @property
    def avg_speed(self) -> float:
        return (self.speed_sum / self.ticks_total) if self.ticks_total else 0.0

    @property
    def pct_on_wall(self) -> float:
        return (self.ticks_on_wall / self.ticks_total) if self.ticks_total else 0.0

    @property
    def pct_on_ground(self) -> float:
        return (self.ticks_on_ground / self.ticks_total) if self.ticks_total else 0.0

    @property
    def pct_in_air(self) -> float:
        return (self.ticks_in_air / self.ticks_total) if self.ticks_total else 0.0

    @property
    def pct_supersonic(self) -> float:
        return (self.ticks_supersonic / self.ticks_total) if self.ticks_total else 0.0

    @classmethod
    def from_player_state(cls, p: PlayerState) -> "PlayerLine":
        return cls(
            name=p.name,
            primary_id=p.primary_id,
            team_num=p.team_num,
            goals=p.goals,
            shots=p.shots,
            assists=p.assists,
            saves=p.saves,
            demos=p.demos,
            touches=p.touches,
            score=p.score,
            is_bot=p.is_bot,
            platform=p.platform,
        )


@dataclass
class BallTouch:
    """A single BallHit captured for heatmap / shot-map rendering."""
    t: float  # seconds since match start
    x: float
    y: float
    z: float
    player: str
    team_num: int
    pre_speed: float
    post_speed: float


# A regulation clock last seen above this many seconds (not counting the 0 a
# forfeit jumps to) means the match stopped early.
EARLY_END = 5


@dataclass
class MatchSummary:
    match_id: str  # MatchGuid if non-empty, else a synthesized uuid
    started_at: float
    ended_at: float
    arena: str
    team0_score: int
    team1_score: int
    team0_name: str
    team1_name: str
    winner_team_num: int  # 0 or 1
    players: list[PlayerLine] = field(default_factory=list)
    is_mvp: dict[str, bool] = field(default_factory=dict)  # primary_id -> True
    crossbar_hits: int = 0
    crossbar_by_team: dict[int, int] = field(default_factory=dict)  # team_num -> posts
    crossbar_by_player: dict[str, int] = field(default_factory=dict)  # player name -> posts
    is_online: bool = False  # MatchGuid present => online/LAN
    color_primary: dict[int, str] = field(default_factory=dict)  # team_num -> hex color
    ball_touches: list[BallTouch] = field(default_factory=list)
    duration_seconds: float = 0.0
    regulation_seconds: float = 0.0   # nominal in-game-clock length (no OT)
    overtime_seconds: float = 0.0     # OT elapsed on the game clock (0 if none)
    is_overtime: bool = False
    clock_left: float = 0.0           # game clock when it stopped short (forfeit, left early)
    goal_events: list[dict] = field(default_factory=list)  # deduped goal records
    statfeed: dict[str, dict[str, int]] = field(default_factory=dict)  # pid -> {event: n}
    # None = freshly aggregated (current AGGREGATOR_VERSION). Set when a summary
    # is reconstructed from a DB row so re-uploads keep the version that
    # actually produced the stats instead of re-stamping the current one.
    parser_version: int | None = None
    # Game.PlaylistId from the feed; None when the game did not send it.
    playlist_id: int | None = None

    def team_name(self, team_num: int) -> str:
        return self.team0_name if team_num == 0 else self.team1_name

    def team_score(self, team_num: int) -> int:
        return self.team0_score if team_num == 0 else self.team1_score

    @property
    def match_type(self) -> str:
        """Best-effort match type.

        PlaylistId is stored but not mapped to names here. A team name that isn't
        "Blue"/"Orange" is almost always a party's CLUB tag carried into
        matchmaking (e.g. "USA", "Justice Jugglers"), NOT a private match. So we
        don't try to tell ranked / casual / private apart from the name; we only
        distinguish what IS observable:
          - No MatchGuid   -> Exhibition (offline)
          - Bots present   -> vs Bots (matchmaking never has them)
          - Otherwise      -> Online
        """
        has_bot = any(p.is_bot for p in self.players)
        if not self.is_online:
            return "Exhibition vs Bots" if has_bot else "Exhibition"
        if has_bot:
            return "Casual vs Bots"
        return "Online"

    def me(self, self_primary_id: str | None = None, self_name: str | None = None) -> PlayerLine | None:
        if self_primary_id:
            for p in self.players:
                if p.primary_id == self_primary_id:
                    return p
        if self_name:
            for p in self.players:
                if p.name == self_name:
                    return p
        if self_primary_id or self_name:
            # A configured identity that matches nobody means this match isn't
            # ours (spectating, a friend playing on this PC, or a wrong-platform
            # id). Guessing here would attribute the W/L, session totals, and
            # Discord embed to the wrong person — better to own up to "not you".
            return None
        for p in self.players:
            if not p.is_bot:
                return p
        return None

    def result_for(self, line: PlayerLine) -> str:
        if line.team_num == self.winner_team_num:
            return "W"
        return "L"


# --- aggregator -------------------------------------------------------------

class MatchAggregator:
    """One per match. Consumes events; produces a MatchSummary on finalize().

    Use:
        agg = MatchAggregator()
        for event_name, parsed in stream:
            agg.handle(event_name, parsed)
        if agg.ended:
            summary = agg.finalize()
    """

    def __init__(self) -> None:
        self.match_guid: str = ""
        self.started_at: float = time.time()
        self.ended_at: float | None = None
        self.last_update: UpdateState | None = None
        self.winner_team_num: int | None = None
        self.crossbar_hits: int = 0
        self._crossbar_by_team: dict[int, int] = {}
        self._crossbar_by_player: dict[str, int] = {}
        # Game-clock of the last COUNTED post, per player — to debounce the
        # burst of CrossbarHit events a single ball-on-bar contact emits.
        self._last_crossbar_clock: dict[str, float] = {}
        # Game-clock tracking (from ClockUpdatedSeconds) for true match length.
        self._reg_max_seconds: float = 0.0
        self._ot_max_seconds: float = 0.0
        self._reg_min_seconds: float | None = None
        self._has_overtime: bool = False
        self._mvp_ids: set[str] = set()  # primary_ids of MVP recipients
        # primary_id -> {statfeed event name: count} (epic saves, demos, ...).
        self._statfeed: dict[str, dict[str, int]] = {}
        # True between GoalReplayStart and GoalReplayEnd. The game re-streams
        # ticks during the goal replay (bReplay=true, ~1000/match measured on
        # real captures) with the REPLAY's car speeds/boost — accumulating them
        # inflated boost_used, air% and supersonic% toward highlight play, so
        # everything derived per-tick is skipped while this is set.
        self._in_goal_replay: bool = False
        # v2.76+: MatchEnded with WinnerTeamNum = -1 means "no contest" (match
        # abandoned/cancelled). It has ended, but there's no result to record.
        self.no_contest: bool = False
        # received_at of the last event handled (when the caller knows it).
        # Lets offline re-aggregation stamp real event times instead of "now".
        self._last_event_at: float | None = None

        # Derived per-player accumulators keyed by primary_id (fall back to name).
        self._lines: dict[str, PlayerLine] = {}
        self._last_boost: dict[str, int] = {}
        # Air-tick bookkeeping: players whose payload has carried a ground/wall
        # flag, and ticks with neither flag seen before that first flag.
        self._ground_flag_seen: set[str] = set()
        self._pending_air: dict[str, int] = {}

        # Ball touch events for heatmap.
        self._ball_touches: list[BallTouch] = []
        # Most recent ball-touch (x, y) per player name, in stream order. Read
        # at GoalScored to pin the scorer's shot and the assister's pass — the
        # touches right BEFORE the goal (replay + kickoff touches arrive after,
        # so they can't pollute it). The goal-line impact point is always at the
        # net; this is where the goal was actually struck from.
        self._last_touch_xy: dict[str, tuple[float, float]] = {}

        # Goal log.
        self._goals: list[dict] = []

    @property
    def ended(self) -> bool:
        return self.winner_team_num is not None or self.no_contest

    @property
    def has_meaningful_play(self) -> bool:
        """An aborted match has no UpdateState with any goal yet."""
        if not self.last_update:
            return False
        return any(p.goals > 0 for p in self.last_update.players) or self.ended

    @staticmethod
    def _player_key(primary_id: str, name: str) -> str:
        """All bots share PrimaryId 'Unknown|0|0', so we must include name
        to distinguish them. Real players are uniquely keyed by primary_id."""
        if not primary_id or primary_id == "Unknown|0|0":
            return f"name:{name}"
        return primary_id

    def handle(self, event_name: str, parsed, raw: dict | None = None,
               received_at: float | None = None) -> None:
        if received_at is not None:
            self._last_event_at = received_at
        if event_name == "MatchCreated" and isinstance(parsed, MatchLifecycle):
            self.match_guid = parsed.match_guid
            # Prefer the event's own capture time: when raw_events are replayed
            # (startup backfill / reprocess) time.time() is the REPLAY moment,
            # which used to stamp whole recovered histories with one bogus date.
            self.started_at = received_at if received_at is not None else time.time()

        elif event_name == "UpdateState" and isinstance(parsed, UpdateState):
            self.last_update = parsed
            if parsed.match_guid:
                self.match_guid = parsed.match_guid
            self._accumulate_tick(parsed)

        elif event_name == "MatchEnded" and isinstance(parsed, MatchEnded):
            if parsed.winner_team_num is not None and parsed.winner_team_num < 0:
                self.no_contest = True
            else:
                self.winner_team_num = parsed.winner_team_num
            self.ended_at = received_at if received_at is not None else time.time()
            if parsed.match_guid:
                self.match_guid = parsed.match_guid

        elif event_name == "GoalReplayStart":
            self._in_goal_replay = True

        elif event_name == "GoalReplayEnd":
            self._in_goal_replay = False

        elif event_name == "CrossbarHit" and self._in_goal_replay:
            # The replay re-shows the bar contact; nothing real happens while
            # the replay plays, so don't let it count a second time.
            return

        elif event_name == "CrossbarHit":
            # A single ball-on-bar contact emits a BURST of CrossbarHit events
            # (~20 over ~0.2s as the ball rolls along the bar). Debounce per
            # player on the game clock so one contact counts once, not 20×.
            # Attribute the post to whoever last touched the ball.
            last = ((raw or {}).get("BallLastTouch") or {}).get("Player") or {}
            nm = last.get("Name")
            team = last.get("TeamNum")
            clock = (self.last_update.game.time_seconds
                     if self.last_update and self.last_update.game else None)
            key = nm or (f"t{team}" if team is not None else "?")
            prev = self._last_crossbar_clock.get(key)
            if clock is not None and prev is not None and abs(clock - prev) < 1.0:
                return  # same contact still lingering on the bar — already counted
            if clock is not None:
                self._last_crossbar_clock[key] = clock
            self.crossbar_hits += 1
            if team is not None:
                self._crossbar_by_team[int(team)] = (
                    self._crossbar_by_team.get(int(team), 0) + 1)
            if nm:
                self._crossbar_by_player[nm] = self._crossbar_by_player.get(nm, 0) + 1

        elif event_name == "ClockUpdatedSeconds" and raw:
            ts = raw.get("TimeSeconds")
            if ts is not None:
                if raw.get("bOvertime"):
                    self._has_overtime = True
                    self._ot_max_seconds = max(self._ot_max_seconds, float(ts))
                else:
                    self._reg_max_seconds = max(self._reg_max_seconds, float(ts))
                    if ts > 0:  # a forfeit jumps straight to 0
                        self._reg_min_seconds = min(float(ts), self._reg_min_seconds
                                                    if self._reg_min_seconds is not None else float(ts))

        elif event_name == "GoalScored" and isinstance(parsed, GoalScored):
            # The Stats API emits exactly one GoalScored per goal (with the real
            # scorer); the goal replay then re-broadcasts a blank copy (empty
            # scorer + 0 speed), which is_replay_echo drops. That blank echo is
            # the ONLY duplicate, so we keep every real goal and don't de-dup
            # further. (The old GoalTime-keyed de-dup merged distinct goals that
            # happened to share a GoalTime — a coarse per-rally counter — and so
            # undercounted high-scoring games.)
            if parsed.is_replay_echo:
                return
            # v2.76 made GoalScored fire during replays too ("Fixed the GoalScored
            # event not triggering in replays"), so a replayed goal can now carry
            # the real scorer. The live goal always fires before GoalReplayStart,
            # so anything inside a replay is a re-broadcast.
            if self._in_goal_replay or (self.last_update and self.last_update.game
                                        and self.last_update.game.is_replay):
                return
            # Snapshot the live game clock at the moment the goal fired, from the
            # most recent tick. TimeSeconds counts DOWN in regulation (it starts
            # near the nominal length) and UP in overtime; the bot's timeline
            # turns this into an elapsed time. Store None when no clock was seen
            # so downstream can show "--" instead of a bogus 0:00.
            game = self.last_update.game if self.last_update else None
            ts = game.time_seconds if game else 0.0
            # Where the goal was struck from (scorer's last touch) and where the
            # assist came from (assister's last touch) — the touches immediately
            # before this goal in the event stream.
            shot = self._last_touch_xy.get(parsed.scorer.name)
            assist = (self._last_touch_xy.get(parsed.assister.name)
                      if parsed.assister else None)
            self._goals.append({
                "goal_time": parsed.goal_time,
                "scorer": parsed.scorer.name,
                "scorer_team": parsed.scorer.team_num,
                "assister": parsed.assister.name if parsed.assister else None,
                "goal_speed": parsed.goal_speed,
                "impact_location": (
                    [parsed.impact_location.x, parsed.impact_location.y, parsed.impact_location.z]
                    if parsed.impact_location else None
                ),
                "shot_location": [shot[0], shot[1]] if shot else None,
                "assist_location": [assist[0], assist[1]] if assist else None,
                "clock_seconds": (float(ts) if ts and ts > 0 else None),
                "is_overtime": bool(game.is_overtime) if game else False,
            })

        elif event_name == "BallHit" and raw:
            self._record_ball_hit(raw)

        elif event_name == "StatfeedEvent" and isinstance(parsed, StatfeedEvent):
            if self._in_goal_replay:
                # Statfeed popups occasionally re-broadcast during the goal
                # replay (measured: ~0.1% of statfeed rows); play is frozen for
                # everyone during a replay, so anything here is an echo.
                return
            # We get name/team, not primary_id - resolve via the last tick.
            pid = None
            if self.last_update and parsed.main_target:
                for p in self.last_update.players:
                    if (p.name == parsed.main_target.name
                            and p.team_num == parsed.main_target.team_num):
                        pid = p.primary_id
                        break
            if pid:
                ev = parsed.event_name
                d = self._statfeed.setdefault(pid, {})
                d[ev] = d.get(ev, 0) + 1
                if ev == "MVP":
                    self._mvp_ids.add(pid)

    def _accumulate_tick(self, update: UpdateState) -> None:
        # Ticks streamed during a goal replay carry the REPLAY's car state
        # (speed/boost/air of the replayed highlight), not live play. Refresh
        # the box-score counters — those stay authoritative — but skip all
        # per-tick derived accumulation for these ticks.
        is_replay_tick = bool(update.game and update.game.is_replay) or self._in_goal_replay
        for p in update.players:
            key = self._player_key(p.primary_id, p.name)
            line = self._lines.get(key)
            if line is None:
                line = PlayerLine.from_player_state(p)
                self._lines[key] = line
            else:
                # Always refresh visible counters from the latest tick - these
                # ARE captured for every player (basic stats).
                line.goals = p.goals
                line.shots = p.shots
                line.assists = p.assists
                line.saves = p.saves
                line.demos = p.demos
                line.touches = p.touches
                line.score = p.score

            if is_replay_tick:
                continue

            # Movement / boost are SPECTATOR-only - emitted by Psyonix for
            # you + your teammates, omitted for opponents. We detect that
            # absence and skip the per-tick accumulation entirely so we
            # don't accidentally report "89% in air" for an opponent whose
            # boolean fields were never sent.
            has_adv = (
                p.speed is not None or p.boost is not None
                or p.is_on_wall is not None or p.is_on_ground is not None
                or p.has_car is not None or p.is_boosting is not None
            )
            if not has_adv:
                continue

            line.ticks_total += 1
            if p.is_on_wall:
                line.ticks_on_wall += 1
            elif p.is_on_ground:
                line.ticks_on_ground += 1
            # The Stats API OMITS a boolean when it is false, and a wall contact
            # also arrives as bOnGround=true. So a tick with neither flag is in
            # the air (air = total - ground - wall), the same rule
            # store.backfill_air_ticks applies to the stored match, so the live
            # Discord post and overlay agree with the database.
            if p.is_on_wall or p.is_on_ground:
                if key not in self._ground_flag_seen:
                    # First flag proves this payload carries ground/wall info:
                    # earlier flagless ticks were air too.
                    self._ground_flag_seen.add(key)
                    line.ticks_in_air += self._pending_air.pop(key, 0)
            elif p.has_car or key in self._ground_flag_seen:
                line.ticks_in_air += 1
            else:
                # Lean payload so far (no bHasCar, never a ground/wall flag):
                # hold the tick; it only counts if a flag shows up later.
                self._pending_air[key] = self._pending_air.get(key, 0) + 1

            if p.speed is not None:
                line.speed_sum += p.speed
                if p.speed > line.speed_max:
                    line.speed_max = p.speed
                if p.speed >= SUPERSONIC_THRESHOLD:
                    line.ticks_supersonic += 1

            # An empty tank is left out of the tick, like a false flag (measured
            # 12/30/2026: 767 of 775 gaps follow boost <= 5 and end at a pickup).
            boost = p.boost
            if boost is None and p.has_car and key in self._last_boost:
                boost = 0
            if boost is not None:
                last = self._last_boost.get(key)
                if last is not None and boost < last:
                    line.boost_used += (last - boost)
                self._last_boost[key] = boost
                # "Near-empty" = low tank, not literally 0. boost <= 1 almost
                # never fired (the metric read 0% for everyone), so use ~12
                # (≈ one boost pad) as the low-boost threshold for future data.
                if boost <= 12:
                    line.ticks_zero_boost += 1
                if boost >= 100:
                    line.ticks_full_boost += 1

            if p.is_boosting:
                line.ticks_boosting += 1

    def _record_ball_hit(self, raw: dict) -> None:
        players = raw.get("Players") or []
        ball = raw.get("Ball") or {}
        loc = ball.get("Location") or {}
        x = float(loc.get("X", 0.0))
        y = float(loc.get("Y", 0.0))
        z = float(loc.get("Z", 0.0))
        t = 0.0
        if self.last_update is not None and self.last_update.game and self.last_update.game.time_seconds is not None:
            t = self.last_update.game.time_seconds
        for p in players:
            name = p.get("Name", "")
            self._ball_touches.append(BallTouch(
                t=t, x=x, y=y, z=z,
                player=name,
                team_num=int(p.get("TeamNum", 0)),
                pre_speed=float(ball.get("PreHitSpeed", 0.0)),
                post_speed=float(ball.get("PostHitSpeed", 0.0)),
            ))
            # Latest touch position per player, for shot/assist pinning at goals.
            self._last_touch_xy[name] = (x, y)

    def _left_with_time_on_clock(self) -> bool:
        g = self.last_update.game
        return not g.is_overtime and g.time_seconds > 0 and not g.has_winner

    def _my_team(self) -> int | None:
        """The recording player's team: the feed gives Boost and Speed only for it."""
        for p in self.last_update.players:
            line = self._lines.get(self._player_key(p.primary_id, p.name))
            if (self._player_key(p.primary_id, p.name) in self._last_boost
                    or (line and line.speed_sum > 0)):
                return p.team_num
        return None

    def finalize(self, force: bool = False) -> MatchSummary | None:
        """Return a MatchSummary for the match.

        Normally requires a real MatchEnded (winner_team_num set). With
        `force=True` — used when RL quit / the socket closed on a match that
        clearly had real play — we infer the winner from the final team scores
        so a completed match isn't lost just because End/Destroy events were
        missed. Still returns None if there's no usable tick state or no play.
        """
        if self.last_update is None or self.no_contest:
            return None
        if self.winner_team_num is None:
            if not (force and self.has_meaningful_play):
                return None
            teams = {t.team_num: t for t in self.last_update.game.teams}
            s0 = teams[0].score if 0 in teams else 0
            s1 = teams[1].score if 1 in teams else 0
            if s0 == s1:
                # Rocket League has no ties: a force-finalized match with equal
                # scores never actually concluded (quit/aborted before a winner).
                # Don't record a phantom result -- the old `s0 >= s1` defaulted
                # every such match to a blue (team 0) win, corrupting records.
                return None
            winner = 0 if s0 > s1 else 1
            if self._left_with_time_on_clock() and self._my_team() == winner:
                # Skipped while ahead: the game sent no result, and leaving is
                # not a win. While behind it stays the loss it is.
                print(f"[session] {self.match_guid}: left early while ahead, no result recorded")
                return None
            self.winner_team_num = winner
            if self.ended_at is None:
                self.ended_at = self._last_event_at or time.time()

        update = self.last_update
        teams_by_num = {t.team_num: t for t in update.game.teams}
        team0 = teams_by_num.get(0)
        team1 = teams_by_num.get(1)
        is_online = bool(self.match_guid)

        # Merge: the accumulator has derived fields; the final tick has
        # the latest counters. Key by player_key so distinct bots (all with
        # primary_id "Unknown|0|0") don't collapse.
        seen: dict[str, PlayerLine] = {}
        for line in self._lines.values():
            seen[self._player_key(line.primary_id, line.name)] = line
        for p in update.players:
            key = self._player_key(p.primary_id, p.name)
            if key not in seen:
                seen[key] = PlayerLine.from_player_state(p)

        players = list(seen.values())
        is_mvp = {pid: True for pid in self._mvp_ids}

        if self.match_guid:
            match_id = self.match_guid
        else:
            # Offline matches have no MatchGuid. A random id here meant every
            # re-aggregation of the same raw events (startup backfill, replay,
            # reprocess) minted a NEW match — duplicating the game on every
            # restart. Hash the stable facts instead so the same match always
            # re-derives the same id. started_at is stable because it comes
            # from the event's received_at on both the live and replay paths.
            seed = "|".join([
                f"{self.started_at:.0f}",
                update.game.arena or "",
                str(team0.score if team0 else 0),
                str(team1.score if team1 else 0),
                *sorted(self._player_key(p.primary_id, p.name) for p in players),
            ])
            match_id = "local-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]

        color_primary: dict[int, str] = {}
        if team0 and team0.color_primary:
            color_primary[0] = team0.color_primary
        if team1 and team1.color_primary:
            color_primary[1] = team1.color_primary

        ended_at = self.ended_at or self._last_event_at or time.time()
        # Best effort: wall clock if it's meaningful (live mode), otherwise
        # estimate from tick count / 30Hz (replay mode).
        wall_dur = max(0.0, ended_at - self.started_at)
        max_ticks = max((p.ticks_total for p in self._lines.values()), default=0)
        tick_dur = max_ticks / 30.0
        duration = wall_dur if wall_dur > tick_dur * 0.5 else tick_dur
        # Round regulation to the nominal whole-minute match length (the clock's
        # first sample is ~299s, not 300); OT elapsed is added on top.
        regulation = (round(self._reg_max_seconds / 60.0) * 60
                      if self._reg_max_seconds else 0.0)

        return MatchSummary(
            match_id=match_id,
            started_at=self.started_at,
            ended_at=ended_at,
            arena=update.game.arena or "",
            team0_score=team0.score if team0 else 0,
            team1_score=team1.score if team1 else 0,
            team0_name=(team0.name if team0 else "Blue") or "Blue",
            team1_name=(team1.name if team1 else "Orange") or "Orange",
            winner_team_num=self.winner_team_num,
            players=players,
            is_mvp=is_mvp,
            crossbar_hits=self.crossbar_hits,
            crossbar_by_team=dict(self._crossbar_by_team),
            crossbar_by_player=dict(self._crossbar_by_player),
            is_online=is_online,
            color_primary=color_primary,
            ball_touches=list(self._ball_touches),
            duration_seconds=duration,
            regulation_seconds=regulation,
            overtime_seconds=self._ot_max_seconds,
            is_overtime=self._has_overtime,
            clock_left=(self._reg_min_seconds if not self._has_overtime
                        and (self._reg_min_seconds or 0) > EARLY_END else 0.0),
            goal_events=list(self._goals),
            statfeed={pid: dict(d) for pid, d in self._statfeed.items()},
            playlist_id=update.game.playlist_id,
        )


# --- session tracker --------------------------------------------------------

@dataclass
class SessionTotals:
    matches_played: int = 0
    wins: int = 0
    losses: int = 0
    goals: int = 0
    assists: int = 0
    saves: int = 0
    shots: int = 0
    demos: int = 0
    current_streak: int = 0  # negative for L-streak
    crossbar_hits: int = 0

    @property
    def win_rate(self) -> float:
        return self.wins / self.matches_played if self.matches_played else 0.0

    @property
    def streak_label(self) -> str:
        if self.current_streak == 0:
            return "—"
        # Letter-first ("W3"/"L2"), matching _last_n_stats, so the bot's
        # streak.startswith("W") win-streak coloring works on this path too
        # (the old "3W" never matched and colored real win streaks red).
        return f"{'W' if self.current_streak > 0 else 'L'}{abs(self.current_streak)}"


class SessionTracker:
    """In-memory running totals for matches finalized this run."""

    def __init__(self, self_primary_id: str | None = None, self_name: str | None = None) -> None:
        self.self_primary_id = self_primary_id
        self.self_name = self_name
        self.totals = SessionTotals()
        self.match_log: list[MatchSummary] = []

    def add(self, summary: MatchSummary) -> None:
        if any(m.match_id == summary.match_id for m in self.match_log):
            # Left and rejoined: the real result replaces the one inferred when
            # he left, so the game counts once.
            log = [m for m in self.match_log if m.match_id != summary.match_id]
            self.match_log, self.totals = [], SessionTotals()
            for m in log:
                self.add(m)
        self.match_log.append(summary)
        me = summary.me(self.self_primary_id, self.self_name)
        if not me:
            return

        won = me.team_num == summary.winner_team_num
        t = self.totals
        t.matches_played += 1
        if won:
            t.wins += 1
            t.current_streak = t.current_streak + 1 if t.current_streak >= 0 else 1
        else:
            t.losses += 1
            t.current_streak = t.current_streak - 1 if t.current_streak <= 0 else -1

        t.goals += me.goals
        t.assists += me.assists
        t.saves += me.saves
        t.shots += me.shots
        t.demos += me.demos
        t.crossbar_hits += summary.crossbar_hits


# --- convenience runner over an iterable of (event_name, parsed) -----------

# Events that show a match is on when MatchCreated was missed.
ADOPT_EVENTS = ("MatchInitialized", "UpdateState", "RoundStarted", "CountdownBegin",
                "GoalScored", "BallHit", "ClockUpdatedSeconds")


def run_aggregation(events: Iterable[tuple],
                    force: bool = False) -> list[MatchSummary]:
    """Run a full event stream through aggregation, returning every
    finalized match.

    By default an aborted match (one that never got a MatchEnded) is dropped.
    With force=True, a match that ended without a MatchEnded but had real play
    is salvaged by inferring the winner from its final scores — mirroring the
    live ingest's finalize(force=True) so the offline recovery/reprocess paths
    (Store.backfill_from_raw_events, Store.reaggregate_matches) don't silently
    drop the forfeits the live path now keeps. Genuine aborts (no tick state /
    no play, or a tied score with no inferable winner) still return None.

    Accepts (event_name, raw_dict, parsed) triples or
    (event_name, raw_dict, parsed, received_at) quadruples. Passing the
    original received_at stamps recovered matches with their real start/end
    times instead of the wall clock at replay time.

    Private-lobby quirk (seen in real captures): the same MatchGuid is reused
    for the post-game lobby segments after MatchDestroyed. Those segments can
    force-salvage into a junk summary carrying the SAME id as the real match,
    so duplicate ids are resolved here: first summary wins, unless a later one
    ended with a real MatchEnded and the kept one was only force-inferred.
    """
    order: list[str] = []
    by_id: dict[str, tuple[bool, MatchSummary]] = {}
    agg: MatchAggregator | None = None

    def _emit(a: MatchAggregator) -> None:
        # force-salvage only when the match never ended cleanly; once
        # winner_team_num is known, force is a no-op (matches the live paths).
        clean = a.ended
        s = a.finalize(force=force and not clean)
        if not s:
            return
        kept = by_id.get(s.match_id)
        if kept is None:
            order.append(s.match_id)
            by_id[s.match_id] = (clean, s)
        elif clean and not kept[0]:
            by_id[s.match_id] = (clean, s)

    for item in events:
        event_name, raw, parsed = item[0], item[1], item[2]
        received_at = item[3] if len(item) > 3 else None
        if event_name == "MatchCreated":
            if agg is not None:
                _emit(agg)
            agg = MatchAggregator()

        if agg is None:
            # Recording joined this match late (MatchCreated missed): take it
            # from here, the way the live ingest does.
            guid = raw.get("MatchGuid") if isinstance(raw, dict) else None
            if (not guid or guid in by_id or event_name not in ADOPT_EVENTS
                    or (raw.get("Game") or {}).get("bReplay")):
                continue
            agg = MatchAggregator()
            agg.match_guid = guid
            if received_at is not None:
                agg.started_at = received_at

        agg.handle(event_name, parsed, raw=raw, received_at=received_at)

        if event_name == "MatchDestroyed":
            _emit(agg)
            agg = None

    if agg is not None:
        _emit(agg)

    return [by_id[mid][1] for mid in order]
