"""Client-side sync: POST each finalized MatchSummary to a central chumstats server.

Hooked into the live pipeline alongside the Discord bot and overlay broadcaster.
Failures are logged but never crash the ingest — local DB stays authoritative
on each friend's machine; the central server is the group-view aggregator.

See `docs/multi-user-network.md` and `server.py` `MatchSummaryUpload` for the wire format.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import asdict
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .session import MatchSummary, AGGREGATOR_VERSION

log = logging.getLogger("chumstats.sync")

RETRY_DELAYS = (1.0, 2.0, 4.0)  # seconds between attempts
CATCH_UP_EVERY = 600.0          # look for matches that never got through
CATCH_UP_DAYS = 3

# HTTP timeouts for the upload POST. The upload runs on the syncer's own asyncio
# drain task — never the ingest reader/worker thread — and the ingest worker only
# ever *enqueues* (a non-blocking put). So from ingest's point of view this is
# fire-and-forget and can never stall the socket drain that keeps RL from
# freezing. The short summary timeout is belt-and-suspenders: a slow or
# unreachable central host (e.g. high Tailscale latency to welsh-macmini) fails
# fast instead of tying up the drain slot for a couple of minutes.
SUMMARY_POST_TIMEOUT = 8.0     # summary uploads are small (a few KB)
FULL_RAW_POST_TIMEOUT = 120.0  # full-raw carries the 30 Hz tick firehose (MBs)


def _player_dict(p, is_mvp: bool) -> dict:
    return {
        "primary_id": p.primary_id, "name": p.name, "team_num": p.team_num,
        "goals": p.goals, "shots": p.shots, "assists": p.assists, "saves": p.saves,
        "demos": p.demos, "touches": p.touches, "score": p.score,
        "is_bot": bool(p.is_bot), "is_mvp": bool(is_mvp), "platform": p.platform,
        "ticks_total": p.ticks_total, "ticks_on_wall": p.ticks_on_wall,
        "ticks_on_ground": p.ticks_on_ground, "ticks_in_air": p.ticks_in_air,
        "ticks_boosting": p.ticks_boosting, "ticks_supersonic": p.ticks_supersonic,
        "ticks_zero_boost": p.ticks_zero_boost, "ticks_full_boost": p.ticks_full_boost,
        "speed_sum": p.speed_sum, "speed_max": p.speed_max, "boost_used": p.boost_used,
    }


def build_payload(summary: MatchSummary, owner_primary_id: str) -> dict | None:
    """Convert a MatchSummary to the upload schema. Returns None if `owner_primary_id`
    isn't in the match (e.g., friend was spectating / not playing this game)."""
    from dataclasses import asdict
    my_p = next((p for p in summary.players if p.primary_id == owner_primary_id), None)
    if my_p is None:
        return None
    others = [p for p in summary.players if p.primary_id != owner_primary_id]
    return {
        "match_id": summary.match_id,
        "parser_version": (summary.parser_version
                           if summary.parser_version is not None else AGGREGATOR_VERSION),
        "started_at": summary.started_at, "ended_at": summary.ended_at,
        "arena": summary.arena,
        "team0_score": summary.team0_score, "team1_score": summary.team1_score,
        "team0_name": summary.team0_name, "team1_name": summary.team1_name,
        "team0_color": summary.color_primary.get(0, ""),
        "team1_color": summary.color_primary.get(1, ""),
        "winner_team_num": summary.winner_team_num,
        "is_online": bool(summary.is_online),
        "playlist_id": summary.playlist_id,
        "crossbar_hits": summary.crossbar_hits,
        "duration_seconds": summary.duration_seconds,
        "regulation_seconds": summary.regulation_seconds,
        "overtime_seconds": summary.overtime_seconds,
        "my_row": _player_dict(my_p, summary.is_mvp.get(my_p.primary_id, False)),
        "other_rows": [_player_dict(p, summary.is_mvp.get(p.primary_id, False))
                       for p in others],
        # Match-level extras — needed for heatmaps + per-goal detail on central.
        "ball_touches": [asdict(b) for b in summary.ball_touches],
        "goal_events":  list(summary.goal_events),
    }


class MatchSyncer:
    """Enqueue MatchSummary → POST to central server. Drained by an async task."""

    def __init__(self, remote_url: str, api_key: str, owner_primary_id: str,
                 store=None, full_raw: bool = False, rebuild=None) -> None:
        self.remote_url = remote_url.rstrip("/") + "/api/v1/match-summary"
        self.api_key = api_key
        self.owner_primary_id = owner_primary_id
        self.store = store      # optional; if set, we attach raw_events
        # full_raw: also ship the 30 Hz UpdateState tick firehose so the central
        # server is a complete raw archive (re-derivable). Default off = summary.
        self.full_raw = full_raw
        # rebuild(store, match_id) -> MatchSummary: turns on catching up on matches
        # that failed to upload (site down) or were recovered at start.
        self.rebuild = rebuild
        self.queue: asyncio.Queue[MatchSummary] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None

    def enqueue(self, summary: MatchSummary) -> None:
        """Enqueue a match for upload.

        Callable from two places:
          - the live ingest *thread* (cmd_run) — a different thread than the
            event loop, so we must hop via call_soon_threadsafe;
          - directly inside the event loop (cmd_push_history / cmd_replay drain
            them on the same thread). There we must put_nowait *synchronously*,
            otherwise the deferred call_soon callback runs after the immediate
            `await queue.join()` has already seen an empty queue and returned —
            the drain gets cancelled before anything is processed and every
            match is silently dropped.
        """
        loop = self._loop
        if not (loop and loop.is_running()):
            # Pre-loop or post-loop drop: log and discard. Local DB still has it.
            log.warning("syncer queue not ready; dropped match %s", summary.match_id)
            return
        try:
            same_thread = asyncio.get_running_loop() is loop
        except RuntimeError:
            same_thread = False  # called from a non-async (ingest) thread
        if same_thread:
            self.queue.put_nowait(summary)
        else:
            loop.call_soon_threadsafe(self.queue.put_nowait, summary)

    async def run(self) -> None:
        self._loop = asyncio.get_running_loop()
        mode = "FULL raw (ticks included)" if self.full_raw else "summary"
        print(f"[sync] enabled ({mode}) -> {self.remote_url}")
        catch_up_at = 0.0
        while True:
            if self.rebuild and self.store and self.queue.empty() and time.monotonic() >= catch_up_at:
                catch_up_at = time.monotonic() + CATCH_UP_EVERY
                await self._catch_up()
            try:
                summary = await asyncio.wait_for(
                    self.queue.get(), CATCH_UP_EVERY if self.rebuild else None)
            except asyncio.TimeoutError:
                continue
            try:
                await self._post_with_retry(summary)
            except Exception:
                log.exception("sync drain loop error")
            finally:
                self.queue.task_done()

    async def _catch_up(self) -> None:
        try:
            ids = await asyncio.to_thread(
                self.store.not_uploaded, self.owner_primary_id,
                time.time() - CATCH_UP_DAYS * 86400)
            for mid in ids:
                s = await asyncio.to_thread(self.rebuild, self.store, mid)
                if s:
                    self.queue.put_nowait(s)
        except Exception:
            log.exception("could not look for matches still to upload")

    def _answered(self, match_id: str) -> None:
        if self.rebuild and self.store:
            try:
                self.store.mark_uploaded(match_id)
            except Exception:
                log.exception("could not note the upload of %s", match_id)

    async def _post_with_retry(self, summary: MatchSummary) -> None:
        payload = build_payload(summary, self.owner_primary_id)
        if payload is None:
            log.info("skipping sync for %s: owner primary_id not in match", summary.match_id)
            return
        # Attach raw_events from the local DB if we have store access. Summary
        # mode excludes the UpdateState firehose; full mode sends everything.
        if self.store is not None:
            payload["raw_events"] = self._fetch_raw_events(summary.match_id)
        body = json.dumps(payload).encode("utf-8")
        last_err: Exception | None = None
        for attempt, delay in enumerate([0.0, *RETRY_DELAYS]):
            if delay:
                await asyncio.sleep(delay)
            try:
                resp = await asyncio.to_thread(self._do_post, body)
                status = resp.get("status_code", 0)
                if 200 <= status < 300:
                    self._answered(summary.match_id)
                    body_json = resp.get("body") or {}
                    print(f"[sync] uploaded {summary.match_id[:8]}... "
                          f"(created={body_json.get('created_match')}, "
                          f"others+{body_json.get('others_inserted', 0)})")
                    return
                if status in (401, 403):
                    log.error("sync rejected (status %s): %s — check CHUMSTATS_API_KEY", status, resp.get("body"))
                    return  # don't retry auth failures
                if 400 <= status < 500:
                    # Validation (422) / result conflict (409): the same body will
                    # fail the same way, so retrying only delays the next upload.
                    log.error("sync rejected %s (status %s): %s",
                              summary.match_id, status, resp.get("body"))
                    self._answered(summary.match_id)
                    return
                last_err = RuntimeError(f"HTTP {status}: {resp.get('body')}")
            except (URLError, OSError) as e:
                last_err = e
                log.warning("sync attempt %d failed: %s", attempt + 1, e)
        log.error("sync gave up on %s after %d attempts: %s",
                  summary.match_id, 1 + len(RETRY_DELAYS), last_err)

    def _fetch_raw_events(self, match_id: str) -> list[dict]:
        """Read the match's raw events from the local DB.

        Summary mode skips the 30 Hz UpdateState firehose to keep uploads and the
        central DB small. Full mode (full_raw=True) sends EVERYTHING, ticks
        included, so the central server holds a complete re-derivable archive."""
        try:
            with self.store._conn() as c:
                if self.full_raw:
                    rows = c.execute(
                        "SELECT event, payload FROM raw_events WHERE match_id = ? "
                        "ORDER BY received_at ASC, id ASC",
                        (match_id,),
                    ).fetchall()
                else:
                    rows = c.execute(
                        "SELECT event, payload FROM raw_events "
                        "WHERE match_id = ? AND event != 'UpdateState' "
                        "ORDER BY received_at ASC, id ASC",
                        (match_id,),
                    ).fetchall()
            return [{"event": r["event"], "payload": r["payload"]} for r in rows]
        except Exception:
            log.exception("failed to fetch raw events for %s", match_id)
            return []

    def _do_post(self, body: bytes) -> dict:
        req = Request(
            self.remote_url, data=body, method="POST",
            headers={
                "Content-Type": "application/json",
                "X-Chumstats-Key": self.api_key,
            },
        )
        try:
            # Full-raw uploads carry the tick firehose (megabytes); give them room.
            timeout = FULL_RAW_POST_TIMEOUT if self.full_raw else SUMMARY_POST_TIMEOUT
            with urlopen(req, timeout=timeout) as r:
                raw = r.read().decode("utf-8") or "{}"
                return {"status_code": r.status, "body": json.loads(raw)}
        except HTTPError as e:
            raw = e.read().decode("utf-8") or "{}"
            try:
                parsed = json.loads(raw)
            except Exception:
                parsed = {"raw": raw}
            return {"status_code": e.code, "body": parsed}
