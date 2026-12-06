"""Plan a two-way cue sync for one track: both programs against what they agreed on last time.

Pure: nothing is read from or written to disk. No tool uses it yet.

  * Changed on one side only: carried to the other.
  * Changed differently on both, or a difference with no record to explain it: the user chooses.
  * A track with any choice outstanding is held back whole.
  * A cue the user chose to keep only in Serato is left there and keeps its slot, so no memory cue takes it. If it
    changes, or Rekordbox puts something else in its slot, the user is asked again.
  * Hot cues keep their slots. Memory cues take slots left free by hot cues and hot loops. A memory cue keeps the
    Serato slot it has until that slot is needed, so it doesn't jump around; new ones take the lowest free slot.

Only cue slots and times are compared. Colors, names and loops are not synced.
"""

from dataclasses import dataclass

from cuebridge.models import Cue
from cuebridge.services.cues.cue_rules import MAX_HOT_CUE_SLOTS
from cuebridge.services.cues.cue_timing import TimingOffset, to_rekordbox_ms, to_serato_ms
from cuebridge.services.cues.sync_record import HOT, MEMORY, CuePair, SeratoCue, TrackRecord

# How close two times must be to count as one cue, when the record can't say. The same as the one-way sync.
TOLERANCE_MS = 1
UNCERTAIN_TOLERANCE_MS = 30

# Plan statuses.
IN_SYNC = "in_sync"
CHANGES = "changes"
NEEDS_CHOICE = "needs_choice"
UNREADABLE = "unreadable"

# Which program a change would write to.
REKORDBOX = "rekordbox"
SERATO = "serato"

ADD = "add"
MOVE = "move"  # same slot, new time
REMOVE = "remove"
RELOCATE = "relocate"  # a memory cue's Serato copy goes to another slot, same time

# Why the user has to choose.
FIRST_SYNC_DIFFERENCE = "first_sync_difference"
BOTH_CHANGED = "both_changed"
MEMORY_CHANGED_IN_SERATO = "memory_changed_in_serato"  # what this should do to the memory cue isn't decided
ALL_CUES_GONE = "all_cues_gone"  # more likely a replaced or reset file than a deletion of everything
LOOP_CONFLICT = "loop_conflict"
TIMING_UNKNOWN = "timing_unknown"  # no correction is known, so a time can't be carried into Rekordbox
UNSUPPORTED_SLOT = "unsupported_slot"
KEPT_CUE_CHANGED = "kept_cue_changed"  # a cue kept only in Serato changed, or Rekordbox now uses its slot


@dataclass(frozen=True)
class Change:
    side: str
    kind: str
    origin: str
    slot: int  # the slot afterwards (for REMOVE, the slot emptied)
    ms: int | None = None  # the time afterwards, in that side's own timing
    old_ms: int | None = None
    old_slot: int | None = None  # for RELOCATE
    check_by_hand: bool = False  # the time was converted with a correction that isn't measured


@dataclass(frozen=True)
class Choice:
    reason: str
    side: str | None = None
    slot: int | None = None
    rekordbox_ms: int | None = None
    serato_ms: int | None = None


@dataclass(frozen=True)
class TrackPlan:
    status: str
    changes: tuple[Change, ...] = ()
    choices: tuple[Choice, ...] = ()
    record: TrackRecord | None = None  # what to remember once the changes are applied and read back
    memory_without_slot: tuple[int, ...] = ()  # Rekordbox times of memory cues Serato has no room for


def keep_in_serato(
    record: TrackRecord | None,
    rekordbox: list[Cue],
    serato: dict[int, int] | None,
    offset: TimingOffset,
) -> TrackRecord | None:
    """The record to save if every choice on this track is answered "leave that cue only in Serato".

    None if the track has no such choice, or if that answer wouldn't settle it: another kind of choice, a slot
    Rekordbox uses, or a change still waiting to be applied (a record must only say what is already true).
    """
    plan = plan_track(record, rekordbox, serato, offset)

    if plan.status != NEEDS_CHOICE:
        return None

    used = {c.cueIndex for c in rekordbox if c.cueType in ("hotcue", "loop")}

    for choice in plan.choices:
        answerable = choice.reason in (FIRST_SYNC_DIFFERENCE, KEPT_CUE_CHANGED) or (
            choice.reason == TIMING_UNKNOWN and choice.rekordbox_ms is None  # a new cue, not a moved one
        )

        if not answerable or choice.side != SERATO or choice.slot in used:
            return None

    chosen = {c.slot for c in plan.choices}
    present = frozenset(slot for slot in chosen if slot in serato)  # a deleted kept cue is simply forgotten

    if record is None:
        result = _planner(rekordbox, serato, offset).first_sync(keeping=present)
    else:
        kept = {c.slot: c for c in record.serato_only if c.slot not in chosen}
        kept.update((slot, SeratoCue(slot, serato[slot])) for slot in present)
        result = _planner(rekordbox, serato, offset).since(TrackRecord(record.pairs, tuple(kept.values())))

    return result.record if result.status == IN_SYNC else None


def _planner(rekordbox: list[Cue], serato: dict[int, int], offset: TimingOffset) -> "_Planner":
    hot = {c.cueIndex: c.timeMs for c in rekordbox if c.cueType == "hotcue" and c.cueIndex is not None}
    memory = {c.timeMs for c in rekordbox if c.cueType == "memory"}
    loops = {c.cueIndex for c in rekordbox if c.cueType == "loop" and c.cueIndex is not None}

    return _Planner(hot, memory, loops, dict(serato), offset)


def plan_track(
    record: TrackRecord | None,
    rekordbox: list[Cue],
    serato: dict[int, int] | None,
    offset: TimingOffset,
) -> TrackPlan:
    """`serato` maps slot to ms. None means it couldn't be read (or has no cue tag), which is never "no cues"."""
    if serato is None:
        return TrackPlan(UNREADABLE)

    hot_cues = [c for c in rekordbox if c.cueType == "hotcue" and c.cueIndex is not None]
    hot = {c.cueIndex: c.timeMs for c in hot_cues}

    # A slot we can't represent, or two hot cues in one, would otherwise look like a deletion.
    odd = sorted(s for s in hot.keys() | serato.keys() if not 0 <= s < MAX_HOT_CUE_SLOTS)

    if odd or len(hot) != len(hot_cues):
        return TrackPlan(NEEDS_CHOICE, choices=(Choice(UNSUPPORTED_SLOT, slot=odd[0] if odd else None),))

    planner = _planner(rekordbox, serato, offset)

    if record is None:
        return planner.first_sync()

    return planner.since(record)


class _Planner:
    def __init__(self, hot, memory, loops, serato, offset):
        self.hot, self.memory, self.loops, self.serato, self.offset = hot, memory, loops, serato, offset
        self.tolerance = UNCERTAIN_TOLERANCE_MS if offset.flagged else TOLERANCE_MS
        self.changes: list[Change] = []
        self.choices: list[Choice] = []
        self.hot_pairs: list[CuePair] = []
        self.memory_pairs: list[CuePair] = []  # memory cues that already have a Serato copy
        self.hot_seen: set[int] = set()  # Rekordbox hot slots dealt with
        self.serato_seen: set[int] = set()
        self.memory_seen: set[int] = set()
        self.disputed_copies: set[int] = set()  # where changed memory copies were in Serato
        self.kept: list[SeratoCue] = []  # staying only in Serato

    def same_cue(self, rekordbox_ms: int, serato_ms: int) -> bool:
        return abs(to_serato_ms(rekordbox_ms, self.offset) - serato_ms) <= self.tolerance

    def choose(self, reason, side=None, slot=None, rekordbox_ms=None, serato_ms=None):
        self.choices.append(Choice(reason, side, slot, rekordbox_ms, serato_ms))

    def pair(self, origin: str, slot: int, rekordbox_ms: int, serato_ms: int) -> None:
        (self.hot_pairs if origin == HOT else self.memory_pairs).append(CuePair(origin, slot, rekordbox_ms, serato_ms))
        self.serato_seen.add(slot)
        (self.hot_seen.add(slot) if origin == HOT else self.memory_seen.add(rekordbox_ms))

    def to_serato(self, kind: str, origin: str, slot: int, rekordbox_ms: int, old_ms: int | None = None) -> int:
        ms = to_serato_ms(rekordbox_ms, self.offset)
        self.changes.append(Change(SERATO, kind, origin, slot, ms, old_ms, check_by_hand=self.offset.flagged))
        return ms

    def to_rekordbox(self, kind: str, slot: int, serato_ms: int, old_ms: int | None = None) -> None:
        if self.offset.confidence == "unverified":
            self.choose(TIMING_UNKNOWN, SERATO, slot, old_ms, serato_ms)
            return

        ms = to_rekordbox_ms(serato_ms, self.offset)
        self.changes.append(Change(REKORDBOX, kind, HOT, slot, ms, old_ms, check_by_hand=self.offset.flagged))
        self.pair(HOT, slot, ms, serato_ms)

    def keep(self, cue: SeratoCue) -> None:
        self.kept.append(cue)
        self.serato_seen.add(cue.slot)

    def match_memory(self, slot: int) -> bool:
        """Pair the Serato cue in `slot` with an unpaired memory cue at the same time, if there is one."""
        # A memory cue a hot cue already stands for gets no copy of its own, so it can't claim one.
        free = self.memory - self.memory_seen - set(self.hot.values())
        near = [ms for ms in free if self.same_cue(ms, self.serato[slot])]

        if not near:
            return False

        best = min(near, key=lambda ms: (abs(to_serato_ms(ms, self.offset) - self.serato[slot]), ms))
        self.pair(MEMORY, slot, best, self.serato[slot])
        return True

    def first_sync(self, keeping: frozenset[int] = frozenset()) -> TrackPlan:
        """With no record, only cues that already agree are accepted. Every other difference is the user's choice."""
        for slot in sorted(keeping):
            self.keep(SeratoCue(slot, self.serato[slot]))

        for slot, ms in sorted(self.hot.items()):
            if slot in self.serato and slot not in self.serato_seen and self.same_cue(ms, self.serato[slot]):
                self.pair(HOT, slot, ms, self.serato[slot])

        for slot in sorted(self.serato.keys() - self.serato_seen):
            if slot in self.loops:
                self.choose(LOOP_CONFLICT, SERATO, slot, serato_ms=self.serato[slot])
            elif not self.match_memory(slot):
                self.choose(FIRST_SYNC_DIFFERENCE, SERATO, slot, serato_ms=self.serato[slot])

        for slot, ms in sorted(self.hot.items()):
            if slot not in self.hot_seen:
                self.choose(FIRST_SYNC_DIFFERENCE, REKORDBOX, slot, rekordbox_ms=ms)

        taken = self.loops | self.hot.keys() | {p.slot for p in self.memory_pairs} | {c.slot for c in self.kept}
        unpaired = self.memory - self.memory_seen - set(self.hot.values())

        if len(taken) < MAX_HOT_CUE_SLOTS:  # with no free slot they are simply left over, not a difference
            for ms in sorted(unpaired):
                self.choose(FIRST_SYNC_DIFFERENCE, REKORDBOX, rekordbox_ms=ms)

        return self.finish()

    def since(self, record: TrackRecord) -> TrackPlan:
        if record.pairs:
            kept_slots = {c.slot for c in record.serato_only}
            gone = [
                side for side, empty in ((REKORDBOX, not (self.hot or self.memory or self.loops)),
                                         (SERATO, not self.serato.keys() - kept_slots))
                if empty
            ]

            if len(gone) == 1:
                return TrackPlan(NEEDS_CHOICE, choices=(Choice(ALL_CUES_GONE, gone[0]),))

        for cue in record.serato_only:
            self.kept_cue_since(cue)

        for old in sorted(record.pairs, key=lambda p: p.slot):
            (self.hot_pair_since if old.origin == HOT else self.memory_pair_since)(old)

        self.new_rekordbox_hot_cues()
        self.new_serato_cues()
        return self.finish()

    def kept_cue_since(self, cue: SeratoCue) -> None:
        theirs, mine = self.serato.get(cue.slot), self.hot.get(cue.slot)

        if theirs == cue.serato_ms and cue.slot not in self.loops:
            if mine is None:
                self.keep(cue)
                return

            if self.same_cue(mine, theirs):  # Rekordbox now has it too
                self.pair(HOT, cue.slot, mine, theirs)
                return

        self.serato_seen.add(cue.slot)
        self.hot_seen.add(cue.slot)
        self.choose(KEPT_CUE_CHANGED, SERATO, cue.slot, mine, theirs)

    def hot_pair_since(self, old: CuePair) -> None:
        slot = old.slot
        mine, theirs = self.hot.get(slot), self.serato.get(slot)
        self.hot_seen.add(slot)
        self.serato_seen.add(slot)

        if slot in self.loops:
            self.choose(LOOP_CONFLICT, REKORDBOX, slot, serato_ms=theirs)
            return

        rekordbox_changed, serato_changed = mine != old.rekordbox_ms, theirs != old.serato_ms

        if rekordbox_changed and serato_changed:
            if mine is None and theirs is None:
                return

            if mine is not None and theirs is not None and self.same_cue(mine, theirs):
                self.pair(HOT, slot, mine, theirs)
            else:
                self.choose(BOTH_CHANGED, slot=slot, rekordbox_ms=mine, serato_ms=theirs)
        elif rekordbox_changed:
            if mine is None:
                self.changes.append(Change(SERATO, REMOVE, HOT, slot, old_ms=theirs))
            else:
                self.pair(HOT, slot, mine, self.to_serato(MOVE, HOT, slot, mine, theirs))
        elif serato_changed:
            if theirs is None:
                self.changes.append(Change(REKORDBOX, REMOVE, HOT, slot, old_ms=mine))
            else:
                self.to_rekordbox(MOVE, slot, theirs, mine)
        else:
            self.pair(HOT, slot, mine, theirs)

    def memory_pair_since(self, old: CuePair) -> None:
        theirs = self.serato.get(old.slot)
        self.serato_seen.add(old.slot)

        if theirs != old.serato_ms:
            self.memory_seen.add(old.rekordbox_ms)
            self.disputed_copies.add(old.serato_ms)
            self.choose(MEMORY_CHANGED_IN_SERATO, SERATO, old.slot, old.rekordbox_ms, theirs)
        elif old.rekordbox_ms not in self.memory:  # deleted or moved in Rekordbox (a moved one comes back as new)
            self.changes.append(Change(SERATO, REMOVE, MEMORY, old.slot, old_ms=theirs))
        else:
            self.pair(MEMORY, old.slot, old.rekordbox_ms, theirs)

    def new_rekordbox_hot_cues(self) -> None:
        for slot, ms in sorted(self.hot.items()):
            if slot in self.hot_seen:
                continue

            if slot in self.serato and slot not in self.serato_seen:  # added on both sides
                if self.same_cue(ms, self.serato[slot]):
                    self.pair(HOT, slot, ms, self.serato[slot])
                else:
                    self.serato_seen.add(slot)
                    self.hot_seen.add(slot)
                    self.choose(BOTH_CHANGED, slot=slot, rekordbox_ms=ms, serato_ms=self.serato[slot])
            else:
                self.pair(HOT, slot, ms, self.to_serato(ADD, HOT, slot, ms))

    def new_serato_cues(self) -> None:
        for slot in sorted(self.serato.keys() - self.serato_seen):
            if slot in self.loops:
                self.choose(LOOP_CONFLICT, SERATO, slot, serato_ms=self.serato[slot])
            elif self.serato[slot] in self.disputed_copies:  # most likely the same copy, moved to this slot
                self.choose(MEMORY_CHANGED_IN_SERATO, SERATO, slot, serato_ms=self.serato[slot])
            elif not self.match_memory(slot):
                self.to_rekordbox(ADD, slot, self.serato[slot])

    def place_memory_cues(self) -> tuple[list[CuePair], list[int]]:
        """The memory cues' Serato slots once the hot cues are settled, and the times that don't fit."""
        covered = {p.rekordbox_ms for p in self.hot_pairs}  # a hot cue at the same time stands for the memory cue
        taken = self.loops | {p.slot for p in self.hot_pairs} | {c.slot for c in self.kept}
        placed: list[CuePair] = []
        waiting: list[tuple[int, CuePair | None]] = []

        for old in self.memory_pairs:
            if old.rekordbox_ms in covered:
                self.changes.append(Change(SERATO, REMOVE, MEMORY, old.slot, old_ms=old.serato_ms))
            elif old.slot in taken:
                waiting.append((old.rekordbox_ms, old))
            else:
                taken.add(old.slot)
                placed.append(old)

        waiting += [(ms, None) for ms in self.memory - self.memory_seen - covered]
        left_over = []

        for ms, old in sorted(waiting, key=lambda w: w[0]):
            slot = next((s for s in range(MAX_HOT_CUE_SLOTS) if s not in taken), None)

            if slot is None:
                left_over.append(ms)

                if old is not None:
                    self.changes.append(Change(SERATO, REMOVE, MEMORY, old.slot, old_ms=old.serato_ms))

                continue

            taken.add(slot)

            if old is None:
                placed.append(CuePair(MEMORY, slot, ms, self.to_serato(ADD, MEMORY, slot, ms)))
            else:
                self.changes.append(Change(
                    SERATO, RELOCATE, MEMORY, slot, old.serato_ms, old.serato_ms, old_slot=old.slot
                ))
                placed.append(CuePair(MEMORY, slot, ms, old.serato_ms))

        return placed, left_over

    def finish(self) -> TrackPlan:
        if self.choices:  # held back whole: no record, and the changes are only there to show
            return TrackPlan(NEEDS_CHOICE, tuple(self.changes), tuple(self.choices))

        placed, left_over = self.place_memory_cues()
        pairs = tuple(sorted(self.hot_pairs + placed, key=lambda p: p.slot))

        kept = tuple(sorted(self.kept, key=lambda c: c.slot))

        return TrackPlan(
            CHANGES if self.changes else IN_SYNC, tuple(self.changes), record=TrackRecord(pairs, kept),
            memory_without_slot=tuple(left_over),
        )
