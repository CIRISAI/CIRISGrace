"""Admission: who may start now, and in plain words why everyone else waits.

Pure functions over plain data, so every rule is a unit test and none needs
a machine. The rules are the shared box's lessons (2026-10 .. 2026-11), each
named where it is enforced:

- AT MOST ``max_heavy`` HEAVY JOBS AT ONCE (default 2). A heavy job is one
  whose expected peak is above ``heavy_gb``. Two UNCAPPED at once is how the
  kernel's OOM killer and systemd-oomd took whole terminal scopes, every agent
  in them; every job now runs hard-capped in its own scope and admission
  reserves each cap, so a second heavy job starts only when both caps fit.
- ADMIT ON PROJECTED MEMORY, NOT CURRENT. A build that has just started has
  not reached its peak. Projected available is ``available now - the
  headroom every running job has still to grow into`` (its expected peak
  minus what it uses now). Granting on ``free -g`` alone overcommitted three
  jobs and the low-memory reaper killed one at 92 %.
- KEEP A FLOOR. Nothing starts unless ``floor_gb`` stays available after its
  expected peak, and its cap fits in what is free: the agents themselves,
  browsers and databases live in that floor, and the cap is the worst case.
- BUDGET THE CAP, NOT THE ESTIMATE. A job may grow to its hard memory cap
  before the kernel stops it, so admission reserves the cap (``budget_gb``).
  Reserving only the estimate let several light jobs, each under its own
  cap, together eat the floor. Heavy or light is still judged on the
  estimate.
- NO ROOM IS KNOWN BESIDE AN UNCAPPED JOB. A running job with no memory
  limit (a legacy scope whose ``memory.max`` is ``max``) may grow into all
  the memory there is, so nothing starts until it ends.
- DISK IS A RESOURCE. Below ``disk_floor_gb`` free, nothing starts: a full
  disk fails every session's writes at once.
- PRIORITY, THEN FIFO; RESERVATIONS ARE KEPT. Critical-path work goes
  first; within a class, the earliest request. A slot promised to a named
  owner is not taken by anyone else's heavy job.
- A JOB THAT CANNOT FIT IS SAID SO AT ONCE. When even an idle box (every
  scheduled job ended) could not hold its best-case need as the box's other
  load stands, its wait reason says IT CANNOT FIT and what to resubmit with,
  and it never becomes the starving head or the critical waiter: it would
  hold everything behind it while it cannot start itself (edge's 45.3.1 clippy,
  --peak 10, sat 21 min at [critical] against 15.2 GB, 2026-11-28).
- AN IDLE HOLD GIVES BACK ITS RESERVATION. A job whose use has stayed at or
  under `idle_fraction` of its estimate for `idle_secs` (a hung test, a waiter)
  reserves only what it uses plus a margin. A kernel `cargo test` stuck on one
  idle thread held 3 GB at 0.01 GB used for over an hour and kept the
  critical path out (2026-11-28).
- A RESERVATION YIELDS TO ANOTHER OWNER'S CRITICAL WORK in time: a critical
  heavy job of another owner that has waited `reserve_yield_secs` is not held
  by the promise (a server reservation held edge's 45.3.1, the 2.24 critical
  path, 2026-11-28).
- LIGHT WORK BACKFILLS, BUT NEVER STARVES THE HEAD. A light job may start
  beside others when it fits. Once the first heavy waiter has waited
  ``starve_secs``, nothing behind it starts until it does.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Dict, List, Optional, Tuple

#: Priority classes, best first.
PRIORITIES = ("critical", "normal", "low")


@dataclass(frozen=True)
class Policy:
    #: 6 GB, down from 8 (Eric, 2026-11-23): with the box's outside load (TLC
    #: model checks run by hand) moved under the scheduler its figures are real,
    #: the PSI gate backs it, and at 8 a 3 GB critical job waited 15 min 0.7 GB
    #: short. Swap is often full here, so the floor is the only spare: not lower.
    floor_gb: float = 6.0
    heavy_gb: float = 4.0
    disk_floor_gb: float = 30.0
    #: Jobs at once, NOT counting light ones (see `Running.light`).
    max_running: int = 4
    #: How long a running job must have stayed at or under SMALL_GB before it
    #: stops counting against `max_running`.
    light_after_secs: float = 300.0
    starve_secs: float = 1800.0
    #: Heavy jobs at once. Each runs hard-capped in its own scope and admission
    #: reserves every cap, so the memory budget, not a count of one, is what
    #: keeps them apart (Eric, 2026-11-20: persist's v62 push needs more than
    #: one heavy build at a time). 1 restores the old one-at-a-time rule.
    max_heavy: int = 2
    #: RECLAIM (Borg's reservation reclamation, on one box): a running job that
    #: has reached its peak and then stayed well under it gives back the
    #: headroom it no longer needs. It must have reached `reach_fraction` of
    #: its estimated peak (the build's link step, say), and then held at or
    #: under `settle_fraction` of that maximum for `settle_secs`. Its
    #: reservation drops to max(used x1.3, used + 1.5 GB). Its hard CAP does
    #: not change, so the job can still grow; the PSI gate below and the floor
    #: are what cover that (edge's 45.1.10 lib test held 9.2 GB at 2.5 GB used
    #: for 17 min after linking while four jobs waited, 2026-11-22).
    reach_fraction: float = 0.7
    settle_fraction: float = 0.5
    settle_secs: float = 120.0
    #: PSI GATE: nothing starts while the box's memory pressure (the share of
    #: the last 10 s some task stalled on memory, /proc/pressure/memory "some
    #: avg10", in %) is above this. A static floor guesses at pressure; PSI
    #: measures it (Meta's oomd/senpai). It only ever holds a start back.
    psi_max: float = 10.0
    #: CPU GATE: while the box's CPU pressure (/proc/pressure/cpu "some avg10",
    #: %) is above this and a scheduled job already runs, a further job waits:
    #: on saturated cores a second build only splits them and both finish
    #: later (load 34 on 32 cores, 2026-11-23). It never holds a job on a box
    #: with nothing scheduled running, a critical job, a small job, or one that
    #: has waited `starve_secs`. A box at load 34/32 read 10-12%.
    cpu_psi_max: float = 25.0
    #: IDLE HOLD: a running job at least this old whose largest use so far is at
    #: or under `idle_fraction` of its estimated peak keeps only
    #: max(used x1.3, used + 1.5 GB) reserved (its cap does not change).
    idle_secs: float = 600.0
    idle_fraction: float = 0.1
    #: A reservation stops holding another owner's CRITICAL heavy job once that
    #: job has waited this long.
    reserve_yield_secs: float = 900.0
    #: AGING: a waiting job moves up one priority class for every
    #: `promote_secs` it has waited (low -> normal -> critical). A steady
    #: stream of critical jobs otherwise holds normal and low work back without
    #: end: holon, Constitution, ratchet and agent jobs waited one to two hours
    #: behind the 62/47 critical path (2026-12-01). 0 disables it.
    promote_secs: float = 2700.0
    #: BACKFILL BY DURATION (EASY backfill, Slurm/Maui): while a critical job
    #: waits for memory, a lower light job whose kind has a measured run time
    #: may still start when it is expected to END before the critical job
    #: could start anyway (the "shadow": when the running jobs it waits on are
    #: expected to end). Where that time is not known (a running job with no
    #: measured run time), only a job expected to end within
    #: `backfill_short_secs` passes. One critical 13 GB hook that needed a
    #: 10 GB job to end froze nine lower jobs for up to 54 min with 16 GB
    #: available, several of them minutes long (2026-12-04). 0 disables it.
    backfill_short_secs: float = 300.0


@dataclass(frozen=True)
class Request:
    id: str
    owner: str
    kind: str
    peak_gb: float
    priority: str = "normal"
    created: float = 0.0
    #: what admission reserves: the job's hard cap (default: the estimate)
    budget_gb: Optional[float] = None
    #: a SMALL job: its measured need stayed at or under SMALL_GB over its last
    #: runs (see `is_small`), so it is admitted against half the floor
    small: bool = False
    #: the class the caller asked for, when waiting promoted it (`promoted`)
    promoted_from: Optional[str] = None
    #: how long this kind is expected to run (see `expected_secs`), or None
    expect_secs: Optional[float] = None

    def heavy(self, p: Policy) -> bool:
        return self.peak_gb > p.heavy_gb

    def budget(self) -> float:
        return max(self.peak_gb, self.budget_gb or 0.0)


@dataclass(frozen=True)
class Running:
    id: str
    owner: str
    kind: str
    peak_gb: float
    used_gb: float = 0.0
    #: the job's hard cap, which it may grow into (default: the estimate)
    budget_gb: Optional[float] = None
    #: no memory limit at all: it may grow into everything available
    uncapped: bool = False
    #: the reservation this job keeps after RECLAIM (see Policy), or None
    reclaimed_gb: Optional[float] = None
    #: how long this kind is expected to run in all, and when it started
    expect_secs: Optional[float] = None
    started: float = 0.0
    #: a small job by its kind's history (see `Request.small`)
    small: bool = False
    #: the most this job has used so far (GB); None when not tracked
    max_used_gb: Optional[float] = None
    #: Budget this job at its cap, the pre-12-08 rule (GRACE_SCHED_BUDGET_CAP=1).
    budget_by_cap: bool = False

    def light(self, policy: "Policy", now: float) -> bool:
        """A job that does not count against `max_running`: a small kind, or
        one that has run `light_after_secs` and never used more than SMALL_GB.
        Memory and CPU pressure still gate everything; only the COUNT ignores
        it. Four holon jobs using 0.0-0.12 GB between them held all four slots
        for over an hour while eight more waited on the count alone
        (Eric, 2026-12-07: "let memory and CPU pressure decide")."""
        if self.uncapped:
            return False
        if self.small:
            return True
        seen = self.max_used_gb if self.max_used_gb is not None else self.used_gb
        return (self.started > 0 and now - self.started >= policy.light_after_secs
                and max(seen, self.used_gb) <= SMALL_GB)

    def remaining_secs(self, now: float) -> Optional[float]:
        """Expected seconds until this job ends; None when not known (no
        measured run time, or it has already run past it)."""
        if self.expect_secs is None or not self.started:
            return None
        left = self.expect_secs - (now - self.started)
        return left if left > 0 else None

    def reserved_gb(self) -> float:
        """What its end gives back to `room`: its use plus its headroom."""
        return self.used_gb + self.headroom_gb()

    def effective_peak(self) -> float:
        return self.peak_gb if self.reclaimed_gb is None else min(self.peak_gb, self.reclaimed_gb)

    def heavy(self, p: Policy) -> bool:
        return self.effective_peak() > p.heavy_gb

    def headroom_gb(self) -> float:
        """What this job may still grow into before its reservation is used.
        Its cap, or after RECLAIM the smaller reservation it settled to."""
        if self.reclaimed_gb is not None:
            return max(0.0, self.reclaimed_gb - self.used_gb)
        if self.budget_by_cap or self.max_used_gb is None:
            return max(0.0, max(self.peak_gb, self.budget_gb or 0.0) - self.used_gb)
        # BUDGET THE ESTIMATE, not the cap (2026-12-08): five jobs reserved
        # 16.5 GB at their caps while using 3.3, and a critical release gate
        # waited an hour with 21-23 GB available. Across 1,102 jobs the median
        # peak was 16% of the estimate and 17 went over it by >1 GB. The cap
        # stays each job's kill line; the floor and the PSI gate absorb the
        # rare overrun. A job already past its estimate is budgeted at what it
        # reached.
        return max(0.0, max(self.peak_gb, self.max_used_gb) - self.used_gb)


def reclaim(peak_gb: float, used_gb: float, max_used_gb: float, settled_since: Optional[float],
            now: float, policy: "Policy", low_since: Optional[float] = None) -> Optional[float]:
    """The reservation a running job settles to after its peak, or None while
    it has not (see Policy.reach_fraction). Never above its estimated peak.

    IDLE HOLD (see Policy.idle_secs): a job whose use has stayed at or under
    `idle_fraction` of its estimate since `low_since`, for that long, settles
    too, without ever reaching its peak (what it used before does not
    matter: the kernel job had used 1.2 GB in its check stage)."""
    if peak_gb <= 0:
        return None
    if (low_since is not None and now - low_since >= policy.idle_secs
            and used_gb <= policy.idle_fraction * peak_gb):
        return round(min(peak_gb, max(used_gb * 1.3, used_gb + 1.5)), 2)
    if settled_since is None:
        return None
    if max_used_gb < policy.reach_fraction * peak_gb:
        return None
    if used_gb > policy.settle_fraction * max_used_gb:
        return None
    if now - settled_since < policy.settle_secs:
        return None
    return round(min(peak_gb, max(used_gb * 1.3, used_gb + 1.5)), 2)


@dataclass(frozen=True)
class Machine:
    available_gb: float
    disk_free_gb: float
    #: /proc/pressure/memory "some avg10" (%), 0 where the kernel has no PSI
    psi_some_avg10: float = 0.0
    #: /proc/pressure/cpu "some avg10" (%), 0 where the kernel has no PSI
    cpu_psi_some_avg10: float = 0.0


@dataclass
class Decision:
    start: List[str] = field(default_factory=list)
    #: request id -> why it waits, in words a person can act on
    waits: Dict[str, str] = field(default_factory=dict)
    projected_gb: float = 0.0


#: Successful runs of a kind before its run time is trusted for BACKFILL.
BACKFILL_RUNS = 3


def expected_secs(secs_history: List[float], margin: float = 1.25) -> Optional[float]:
    """How long a kind is expected to run: the longest of its last five
    successful runs, with a margin. None until it has BACKFILL_RUNS of them."""
    if len(secs_history) < BACKFILL_RUNS:
        return None
    return max(secs_history[-5:]) * margin


def shadow_secs(need_gb: float, room: float, running: List[Running], now: float) -> Tuple[Optional[float], str]:
    """In how many seconds a job that needs `need_gb` of projected room could
    start, as the running jobs end at their expected times, and the job whose
    end it waits on. (None, name) when that depends on a job whose end is not
    known; (None, "") when even every running job ending would not make room."""
    known = sorted(((j.remaining_secs(now), j) for j in running if j.remaining_secs(now) is not None),
                   key=lambda t: t[0])
    unknown = [j for j in running if j.remaining_secs(now) is None]
    for left, j in known:
        room += j.reserved_gb()
        if room >= need_gb:
            return left, f"{j.owner}:{j.kind}"
    for j in sorted(unknown, key=lambda j: -j.reserved_gb()):
        room += j.reserved_gb()
        if room >= need_gb:
            return None, f"{j.owner}:{j.kind}"
    return None, ""


def promoted(r: Request, now: float, policy: Policy) -> Request:
    """`r` at the priority its waiting has earned (see Policy.promote_secs)."""
    if policy.promote_secs <= 0 or r.priority not in PRIORITIES:
        return r
    steps = int(max(0.0, now - r.created) // policy.promote_secs)
    rank = max(0, PRIORITIES.index(r.priority) - steps)
    return r if PRIORITIES[rank] == r.priority else replace(r, priority=PRIORITIES[rank], promoted_from=r.priority)


def order(queue: List[Request], policy: Optional["Policy"] = None) -> List[Request]:
    """Highest class first; within a class, first in first out by when each
    job ENTERED that class. A job its caller submitted there entered when it
    was submitted; one that waited its way up (AGING) entered when it was
    promoted, `promote_secs` per class climbed after it was submitted.
    2026-12-08: a normal job promoted to critical after 45 min, submitted 22 s
    before a caller-critical release gate, took the 14.2 GB the gate fitted in
    and held it out for another hour; by entry it is 45 min behind the gate.
    An aged job still passes critical work that came in after its promotion."""
    rank = {p: i for i, p in enumerate(PRIORITIES)}
    step = policy.promote_secs if policy is not None else 0.0

    def entered(r: Request) -> float:
        if not r.promoted_from or step <= 0:
            return r.created
        climbed = rank.get(r.promoted_from, 0) - rank.get(r.priority, 0)
        return r.created + max(0, climbed) * step

    return sorted(queue, key=lambda r: (rank.get(r.priority, len(PRIORITIES)), entered(r), r.id))


def projected(machine: Machine, running: List[Running]) -> float:
    return machine.available_gb - sum(r.headroom_gb() for r in running)


def decide(
    queue: List[Request],
    running: List[Running],
    machine: Machine,
    policy: Policy = Policy(),
    reserved_for: Optional[str] = None,
    reserved_exclusive: bool = False,
    now: float = 0.0,
) -> Decision:
    d = Decision()
    queue = [promoted(r, now, policy) for r in queue]
    room = projected(machine, running)
    # What this box could ever give a job: what is available now plus what the
    # scheduled jobs use (all of it comes back when they end).
    capacity = machine.available_gb + sum(j.used_gb for j in running if not j.uncapped)
    d.projected_gb = round(room, 1)
    heavy_holders: List[str] = [f"{r.owner}:{r.kind}" for r in running if r.heavy(policy)]
    count = sum(1 for j in running if not j.light(policy, now))
    head_starving: Optional[Request] = None
    #: A critical heavy job that could not start this pass. Nothing heavy of a
    #: lower class starts until it does, so memory a normal job would take is
    #: there for it the moment running jobs free it (Eric, 2026-11-20: persist
    #: v62 is the critical path; an edge test lane started beside a waiting
    #: critical lane would hold its memory for ten minutes).
    critical_waiting: Optional[Request] = None
    #: A critical job (heavy or light) that has not started this pass, for any
    #: reason. Lower-priority jobs leave it the last slot.
    critical_pending: Optional[Request] = None
    #: what the critical job waiting for memory needs, for BACKFILL's shadow
    critical_need: Optional[float] = None
    running_at_start = list(running)
    room_at_start = room

    if machine.psi_some_avg10 > policy.psi_max:
        for r in queue:
            d.waits[r.id] = (
                f"memory pressure: tasks stalled on memory {machine.psi_some_avg10:.0f}% of the last "
                f"10 s (over {policy.psi_max:.0f}%); waiting for it to ease"
            )
        return d

    if machine.disk_free_gb < policy.disk_floor_gb:
        for r in queue:
            d.waits[r.id] = (
                f"disk: {machine.disk_free_gb:.0f} GB free, under the {policy.disk_floor_gb:.0f} GB "
                "floor; free space (old target dirs) before anything starts"
            )
        return d

    unbounded = next((r for r in running if r.uncapped), None)
    if unbounded is not None:
        for r in queue:
            d.waits[r.id] = (
                f"{unbounded.owner}:{unbounded.kind} runs with no memory cap, so no free memory can be "
                "promised beside it; waiting until it ends"
            )
        return d

    for r in order(queue, policy):
        # `order` puts every critical job first, so by the time a lower one is
        # judged, `critical_pending` is a critical job that did not start.
        if r.priority == "critical" and critical_pending is None:
            critical_pending = r
        # BACKFILL past a starving head (Slurm's idea, sized to this box): a
        # SMALL job (measured need <= SMALL_GB on its last runs) may still
        # start, because it takes too little to matter to the head and ends
        # soon. Everything else waits behind the head. One 9.5 GB lane that
        # could not fit held five jobs for 30+ min, two of them commit hooks
        # and a 0.3 GB test (2026-11-22).
        # A job submitted critical is not held behind a starving head that was
        # submitted at a LOWER class (aging may have promoted it): the
        # starving rule keeps memory for a waiting job against jobs of its own
        # class and below, not against the critical path (2026-12-07: a server
        # critical build that fitted waited behind an edge clippy that could
        # not fit at all).
        if (head_starving is not None and not r.small
                and not (r.priority == "critical" and r.promoted_from is None
                         and (head_starving.promoted_from or head_starving.priority) != "critical")):
            d.waits[r.id] = (
                f"behind {head_starving.owner}:{head_starving.kind}, which has waited "
                f"{(now - head_starving.created) / 60:.0f} min; nothing passes it now"
            )
            continue
        # SLOTS FOR THE CRITICAL PATH. A critical job may take one slot past
        # max_running, and while a critical job waits, no lower-priority job
        # takes the last ordinary slot. Three light holon jobs and a kernel
        # fixture filled all four slots while edge 47's critical compile and
        # persist's critical hook waited 7 min with 14.9 GB free (2026-11-29).
        limit = policy.max_running + (1 if r.priority == "critical" else 0)
        if count >= limit and not r.small:
            d.waits[r.id] = f"{count} jobs running, the most this box runs at once"
            continue
        # And while a critical job waits for MEMORY, no lower job that is not
        # small takes memory: every GB a 3 GB holon test held was a GB edge
        # 47's critical clippy still lacked (2026-11-29).
        if (r.priority != "critical" and critical_pending is not None and not r.small
                and r.peak_gb > SMALL_GB
                and str(d.waits.get(critical_pending.id, "")).startswith("memory")):
            # BACKFILL BY DURATION: see Policy.backfill_short_secs.
            fits_before = False
            if (policy.backfill_short_secs > 0 and r.expect_secs is not None
                    and not r.heavy(policy) and critical_need is not None):
                shadow, _ = shadow_secs(critical_need, room_at_start, running_at_start, now)
                fits_before = r.expect_secs <= (policy.backfill_short_secs if shadow is None else shadow)
            if not fits_before:
                d.waits[r.id] = (
                    f"the critical {critical_pending.owner}:{critical_pending.kind} is waiting "
                    "for memory; nothing lower takes memory until it starts"
                    + ("" if r.expect_secs is not None or r.heavy(policy) else
                       f" (a light job passes once its kind has {BACKFILL_RUNS} measured runs "
                       "that end before it could start)")
                )
                continue
        if (r.priority != "critical" and critical_pending is not None and not r.small
                and count >= policy.max_running - 1):
            d.waits[r.id] = (
                f"the last slot is kept for the critical {critical_pending.owner}:"
                f"{critical_pending.kind}, which is waiting"
            )
            continue
        if (machine.cpu_psi_some_avg10 > policy.cpu_psi_max and (count > 0 or running)
                and r.priority != "critical" and not r.small
                and now - r.created < policy.starve_secs):
            d.waits[r.id] = (
                f"cpu: tasks waited on the cores {machine.cpu_psi_some_avg10:.0f}% of the last 10 s "
                f"(over {policy.cpu_psi_max:.0f}%) with {count} job(s) running; waiting for cores"
            )
            continue
        heavy = r.heavy(policy)
        # An EXCLUSIVE reservation (a release certify): nothing of another owner
        # starts, light work included; running jobs drain and the owner's own
        # jobs are admitted by the ordinary memory rules.
        if reserved_exclusive and reserved_for and r.owner != reserved_for:
            d.waits[r.id] = f"the box is reserved for {reserved_for} (exclusive): waiting for it to release"
            continue
        if heavy and critical_waiting is not None and r.priority != "critical":
            d.waits[r.id] = (
                f"behind the critical {critical_waiting.owner}:{critical_waiting.kind}: no other "
                "heavy job starts until it does"
            )
            continue
        # A reservation is a promise a person made: only a job its CALLER marked
        # critical passes it, never one that aged into the class.
        yields = (r.priority == "critical" and r.promoted_from is None
                  and now - r.created >= policy.reserve_yield_secs)
        if heavy and reserved_for and r.owner != reserved_for and not yields:
            d.waits[r.id] = (
                f"the heavy slot is promised to {reserved_for} (until it unreserves; a critical job "
                f"passes after {policy.reserve_yield_secs / 60:.0f} min)"
            )
            continue
        if heavy and len(heavy_holders) >= policy.max_heavy:
            if policy.max_heavy == 1:
                d.waits[r.id] = f"one heavy job at a time: {heavy_holders[0]} holds it"
            else:
                d.waits[r.id] = (f"{policy.max_heavy} heavy jobs at a time: "
                                 f"{', '.join(heavy_holders)} hold the slots")
            if now - r.created >= policy.starve_secs:
                head_starving = r
            if r.priority == "critical":
                critical_waiting = critical_waiting or r
            continue
        # The cap must fit in what is projected free (the worst case: the job
        # grows to its cap), and the EXPECTED peak must leave the floor. The
        # floor on top of the cap asked a 14 GB job for 22 GB free on a 31 GB
        # box, and an empty box admitted nothing (2026-11-19).
        need = max(r.budget(), r.peak_gb + policy.floor_gb)
        # An IDLE box: no job runs and none has started this pass. The lone
        # job is hard-capped, so the floor need only cover the sessions beside
        # it, not a second job's growth: its cap plus HALF the floor, never
        # more than the ordinary rule. On an empty box, the full floor on top
        # of a margin-inflated peak held persist's lib nextest forever (14.4 +
        # 8 = 22.4 GB against 22.0 free, nothing running, 2026-11-20).
        # A LIGHT job beside it (at or under heavy_gb) does not end "idle": its
        # memory is already reserved in `room`, and it cannot grow past its
        # cap. Only another heavy job does. A 2 GB localize task held persist's
        # critical clippy (13.2 + 8 = 21.2 GB against 21.0 free) while it used
        # 0.02 GB (2026-11-21).
        # A SMALL job (measured need at or under SMALL_GB on each of its last
        # LEARN_BELOW_RUNS runs): its cap must still fit, but its expected peak
        # leaves only HALF the floor, even beside a heavy job. Four short jobs
        # (persist's sqlite lane needing 0.1-0.24 GB, commit hooks) waited
        # 7-17 min behind one edge test that had reserved 9.2 GB and was using
        # 1.9 (2026-11-22). The full floor stays for everything else.
        if r.small:
            need = min(need, max(r.budget(), r.peak_gb + policy.floor_gb / 2))
        if not any(j.heavy(policy) for j in running) and not heavy_holders:
            # The cap plus a quarter of the floor (the worst case, the job at its
            # cap), and the EXPECTED peak plus half the floor (the sessions beside
            # it). Caps sit close to the measured peak (runner.default_cap), so
            # the two agree within a couple of GB; cap + floor/2 alone held a
            # measured 10 GB build off a 15.5 GB idle box (2026-11-21).
            need = min(need, max(r.budget() + policy.floor_gb / 4, r.peak_gb + policy.floor_gb / 2))
        # The best this job could ever be asked for: the idle-box rule.
        best = min(max(r.budget(), r.peak_gb + policy.floor_gb),
                   max(r.budget() + policy.floor_gb / 4, r.peak_gb + policy.floor_gb / 2))
        if r.small:
            best = min(best, max(r.budget(), r.peak_gb + policy.floor_gb / 2))
        if room < need:
            d.waits[r.id] = (
                f"memory: needs {r.budget():.1f} GB for its cap and {r.peak_gb:.1f} GB plus the "
                f"{policy.floor_gb:.0f} GB floor for its expected peak, "
                f"{room:.1f} GB projected free once running jobs reach their peaks"
            )
            if critical_pending is r and critical_need is None:
                critical_need = need
            if r.priority == "critical" and best <= capacity:
                shadow, blocker = shadow_secs(need, room, running_at_start, now)
                if shadow is not None:
                    d.waits[r.id] += f"; expected to start in about {max(1, round(shadow / 60))} min, when {blocker} ends"
                elif blocker:
                    d.waits[r.id] += f"; it starts when {blocker} ends, and no run time is known for that"
            if best > capacity:
                d.waits[r.id] += (
                    f". IT CANNOT FIT as the box stands: it needs {best:.1f} GB even on an idle box, "
                    f"and with every scheduled job ended this box frees {capacity:.1f} GB; unless "
                    "other load leaves, it waits forever. Resubmit with --peak near its measured need"
                )
            # A job that CANNOT FIT as the box stands never holds the queue: it
            # cannot start whatever else waits, so making it the starving head
            # (or the critical waiter) only stops everything behind it. A
            # persist nextest at a 15.1 GB estimate (18.1 GB needed, 15.6 GB
            # possible) became the head after 30 min and held edge's critical
            # 46.0 clippy, a server clippy and three more (2026-11-29).
            cannot_fit = best > capacity
            if heavy and not cannot_fit and now - r.created >= policy.starve_secs:
                head_starving = r
            if heavy and not cannot_fit and r.priority == "critical":
                critical_waiting = critical_waiting or r
            continue
        d.start.append(r.id)
        if critical_pending is r:
            critical_pending = None
        room -= r.budget()
        if not r.small:
            count += 1
        if heavy:
            heavy_holders.append(f"{r.owner}:{r.kind}")
    return d


#: The peak a job with no declaration and no history is admitted at.
UNKNOWN_PEAK_GB = 6.0

#: Measured runs before a kind's own history may set its estimate BELOW what
#: its caller declared (and before it may count as a small job).
LEARN_BELOW_RUNS = 3

#: The least an estimate learned below a declaration goes to.
LEARNED_MIN_GB = 0.5

#: A job whose measured need stayed at or under this on each of its last
#: LEARN_BELOW_RUNS runs is a small job (`Request.small`).
SMALL_GB = 1.0


def is_small(need_history_gb: List[float]) -> bool:
    """Whether a kind's measured NEED (anonymous memory, not page cache) stayed
    small on each of its last runs: at least LEARN_BELOW_RUNS of them, every
    one of the last five at or under SMALL_GB."""
    recent = need_history_gb[-5:]
    return len(need_history_gb) >= LEARN_BELOW_RUNS and max(recent) <= SMALL_GB


def estimate_peak(
    declared_gb: Optional[float],
    history_gb: List[float],
    default_gb: float = UNKNOWN_PEAK_GB,
    margin: float = 1.15,
) -> Tuple[float, str]:
    """The peak to admit on, and where it came from.

    The larger of what the caller declared and what this kind of job really
    reached the last few times (the cgroup's own ``memory.peak``, which sees
    the spike a one-second poll misses), with a margin. A first-time job with
    no declaration takes ``default_gb``.
    """
    seen = max(history_gb[-5:]) * margin if history_gb else None
    if declared_gb is not None and seen is not None:
        if seen > declared_gb:
            return round(seen, 1), f"learned ({len(history_gb)} runs, above the declared {declared_gb:g})"
        # Learned BELOW the declaration, once the kind has enough measured
        # runs: a declaration is a caller's guess and the runs are the box's
        # measurement. persist's sqlite lane was declared 3 GB and measured
        # 0.1-0.24 GB on every run, and was admitted at 3 GB + the floor each
        # time (2026-11-22). The CAP keeps the declaration (runner.plan), so a
        # run that does grow is not killed early; only admission learns.
        if len(history_gb) >= LEARN_BELOW_RUNS:
            low = max(round(seen, 1), LEARNED_MIN_GB)
            if low < declared_gb:
                return low, f"learned ({len(history_gb)} runs, below the declared {declared_gb:g})"
        return float(declared_gb), "declared"
    if declared_gb is not None:
        return float(declared_gb), "declared"
    if seen is not None:
        return round(seen, 1), f"learned ({len(history_gb)} runs)"
    return default_gb, "default (no declaration, no history)"
