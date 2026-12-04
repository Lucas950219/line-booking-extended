from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
import heapq
from typing import Callable


@dataclass
class ReservationRecord:
    """Confirmed or cancelled reservation stored in the Hash Table index."""

    booking_id: int
    reference: str
    customer_id: str
    name: str
    phone: str
    starts_at: datetime
    ends_at: datetime
    people: int
    table_size: int
    table_ids: tuple[int, ...]
    status: str = "confirmed"  # "confirmed" | "cancelled"
    reminder_sent: bool = False
    reminder_version: int = 1
    created_at: datetime | None = None
    cancelled_at: datetime | None = None
    event_id: str = ""
    offer_id: str | None = None
    table_groups: tuple[tuple[int, int], ...] = field(default_factory=tuple)


@dataclass
class WaitlistEntry:
    """Waitlist queue entry tracked by both Queue (deque) and Hash Table."""

    waitlist_num: int
    waitlist_id: str
    customer_id: str
    name: str
    phone: str
    starts_at: datetime
    ends_at: datetime
    people: int
    table_size: int
    status: str = "waiting"  # "waiting" | "offered" | "promoted" | "expired" | "cancelled"
    created_at: datetime | None = None
    promoted_reservation_id: str | None = None

    @property
    def slot_key(self) -> str:
        return self.starts_at.isoformat(timespec="minutes")


@dataclass
class WaitlistHold:
    """Bonus feature: 10-minute exclusive table hold offered to front of waitlist."""

    waitlist_id: str
    customer_id: str
    name: str
    phone: str
    starts_at: datetime
    ends_at: datetime
    people: int
    table_size: int
    table_id: int
    offered_at: datetime
    expires_at: datetime
    status: str = "active"  # "active" | "confirmed" | "expired" | "declined"
    version: int = 1


@dataclass
class PendingWaitlistOffer:
    """Awaiting user's '候補' / '取消' decision when a slot is full."""

    customer_id: str
    name: str
    phone: str
    starts_at: datetime
    ends_at: datetime
    people: int
    table_size: int
    created_at: datetime
    expires_at: datetime


@dataclass
class PendingDuplicateBooking:
    """Feature ④: awaiting user's '確認' / '取消' on overlapping phone booking.

    Stored separately from reservations so it NEVER occupies a table before confirmation.
    """

    customer_id: str
    name: str
    phone: str
    starts_at: datetime
    ends_at: datetime
    people: int
    table_size: int
    conflict_summary: str
    created_at: datetime
    expires_at: datetime


class WaitlistQueueManager:
    """Feature ①: Waitlist FIFO Queues using collections.deque.

    Maintains two separate deques per time slot:
      key = (slot_iso_minutes, table_size) where table_size in {2, 4}.
    """

    def __init__(self) -> None:
        self.queues: dict[tuple[str, int], deque[str]] = {}

    def _queue_for(self, slot_key: str, table_size: int) -> deque[str]:
        key = (slot_key, table_size)
        queue = self.queues.get(key)
        if queue is None:
            queue = deque()
            self.queues[key] = queue
        return queue

    def enqueue(self, slot_key: str, table_size: int, waitlist_id: str, is_active: Callable[[str], bool]) -> int:
        """Append waitlist_id to tail of the slot's deque in O(1) and return 1-based position."""
        queue = self._queue_for(slot_key, table_size)
        queue.append(waitlist_id)
        pos = self.position(slot_key, table_size, waitlist_id, is_active)
        return pos if pos is not None else len(queue)

    def dequeue(self, slot_key: str, table_size: int, is_active: Callable[[str], bool]) -> str | None:
        """Pop the earliest still-waiting entry from the front of the deque in amortized O(1)."""
        key = (slot_key, table_size)
        queue = self.queues.get(key)
        if not queue:
            return None
        while queue:
            waitlist_id = queue.popleft()
            if is_active(waitlist_id):
                if not queue:
                    self.queues.pop(key, None)
                return waitlist_id
        self.queues.pop(key, None)
        return None

    def remove(self, slot_key: str, table_size: int, waitlist_id: str) -> bool:
        """Remove a specific cancelled waitlist_id from its deque in O(m)."""
        key = (slot_key, table_size)
        queue = self.queues.get(key)
        if not queue:
            return False
        try:
            queue.remove(waitlist_id)
        except ValueError:
            return False
        if not queue:
            self.queues.pop(key, None)
        return True

    def position(self, slot_key: str, table_size: int, waitlist_id: str, is_active: Callable[[str], bool]) -> int | None:
        """Return 1-based queue position among active waiting entries in O(m)."""
        queue = self.queues.get((slot_key, table_size))
        if not queue:
            return None
        rank = 0
        for wid in queue:
            if not is_active(wid):
                continue
            rank += 1
            if wid == waitlist_id:
                return rank
        return None

    def active_entries(self, slot_key: str, table_size: int, is_active: Callable[[str], bool]) -> list[str]:
        """List active waitlist IDs in FIFO order for a slot and table size."""
        queue = self.queues.get((slot_key, table_size))
        if not queue:
            return []
        return [wid for wid in queue if is_active(wid)]

    def matching_slots(self, table_size: int) -> list[str]:
        """Return all slot keys that currently have a non-empty queue for table_size."""
        return sorted(slot for (slot, size), queue in self.queues.items() if size == table_size and queue)

    def total_queued(self, is_active: Callable[[str], bool]) -> int:
        return sum(1 for queue in self.queues.values() for wid in queue if is_active(wid))

    def clear(self) -> None:
        self.queues.clear()


class ReminderMinHeap:
    """Feature ②: Meal Reminder Priority Queue using Python heapq (Min-Heap).

    Heap elements are tuples: (remind_at_iso, sequence, reservation_reference, version).
    Cancelled or rescheduled reminders use O(1) lazy invalidation and are skipped upon pop.
    """

    def __init__(self) -> None:
        self._heap: list[tuple[str, int, str, int]] = []
        self._seq: int = 0

    def push(self, reference: str, remind_at: datetime, version: int) -> None:
        """Insert a reminder in O(log n)."""
        self._seq += 1
        heapq.heappush(self._heap, (remind_at.isoformat(timespec="seconds"), self._seq, reference, version))

    def peek_time(self) -> str | None:
        """Inspect earliest reminder timestamp in O(1)."""
        return self._heap[0][0] if self._heap else None

    def pop_due(self, now: datetime) -> list[tuple[str, int]]:
        """Pop all entries with remind_at <= now in O(k log n)."""
        now_iso = now.isoformat(timespec="seconds")
        due: list[tuple[str, int]] = []
        while self._heap and self._heap[0][0] <= now_iso:
            _, _, reference, version = heapq.heappop(self._heap)
            due.append((reference, version))
        return due

    def __len__(self) -> int:
        return len(self._heap)

    def clear(self) -> None:
        self._heap.clear()
        self._seq = 0


class HoldExpiryMinHeap:
    """Bonus feature: Earliest-expiring waitlist hold Priority Queue using heapq (Min-Heap).

    Heap elements are tuples: (expires_at_iso, sequence, waitlist_id, version).
    Confirmed or declined holds use O(1) lazy invalidation and are skipped upon pop.
    """

    def __init__(self) -> None:
        self._heap: list[tuple[str, int, str, int]] = []
        self._seq: int = 0

    def push(self, waitlist_id: str, expires_at: datetime, version: int) -> None:
        """Insert a hold deadline in O(log h)."""
        self._seq += 1
        heapq.heappush(self._heap, (expires_at.isoformat(timespec="seconds"), self._seq, waitlist_id, version))

    def pop_expired(self, now: datetime) -> list[tuple[str, int]]:
        """Pop all holds whose expires_at <= now in O(k log h)."""
        now_iso = now.isoformat(timespec="seconds")
        expired: list[tuple[str, int]] = []
        while self._heap and self._heap[0][0] <= now_iso:
            _, _, waitlist_id, version = heapq.heappop(self._heap)
            expired.append((waitlist_id, version))
        return expired

    def __len__(self) -> int:
        return len(self._heap)

    def clear(self) -> None:
        self._heap.clear()
        self._seq = 0


class BookingHashIndex:
    """Features ③ & ④: Hash Table indices using Python dict.

    - reservations_by_id:    reference (e.g. 'R0001') -> ReservationRecord      [O(1)]
    - reservations_by_phone: normalized phone -> list[reference]                [O(1) + O(k)]
    - waitlist_by_id:        waitlist_id (e.g. 'W001') -> WaitlistEntry         [O(1)]
    - waitlist_by_phone:     normalized phone -> list[waitlist_id]              [O(1) + O(w)]
    - active_holds_by_wid:   waitlist_id -> WaitlistHold                        [O(1)]
    - pending_duplicates:    customer_id -> PendingDuplicateBooking             [O(1)]
    - pending_waitlist_offers: customer_id -> PendingWaitlistOffer              [O(1)]
    """

    def __init__(self) -> None:
        self.reservations_by_id: dict[str, ReservationRecord] = {}
        self.reservations_by_phone: dict[str, list[str]] = {}
        self.waitlist_by_id: dict[str, WaitlistEntry] = {}
        self.waitlist_by_phone: dict[str, list[str]] = {}
        self.active_holds_by_wid: dict[str, WaitlistHold] = {}
        self.pending_duplicates: dict[str, PendingDuplicateBooking] = {}
        self.pending_waitlist_offers: dict[str, PendingWaitlistOffer] = {}

    def index_reservation(self, record: ReservationRecord) -> None:
        """Insert or update reservation in ID and phone hash tables in O(1)."""
        self.reservations_by_id[record.reference] = record
        if record.phone:
            bucket = self.reservations_by_phone.setdefault(record.phone, [])
            if record.reference not in bucket:
                bucket.append(record.reference)

    def get_reservation(self, reference: str) -> ReservationRecord | None:
        """Direct O(1) lookup by reservation ID."""
        return self.reservations_by_id.get(reference.upper())

    def reservations_for_phone(self, normalized_phone: str, *, active_only: bool = True) -> list[ReservationRecord]:
        """O(1) phone hash lookup + O(k) scan of only this phone's bookings."""
        refs = self.reservations_by_phone.get(normalized_phone, ())
        results = [self.reservations_by_id[ref] for ref in refs if ref in self.reservations_by_id]
        if active_only:
            results = [rec for rec in results if rec.status == "confirmed"]
        results.sort(key=lambda rec: (rec.starts_at, rec.booking_id))
        return results

    def index_waitlist(self, entry: WaitlistEntry) -> None:
        """Insert or update waitlist entry in ID and phone hash tables in O(1)."""
        self.waitlist_by_id[entry.waitlist_id] = entry
        if entry.phone:
            bucket = self.waitlist_by_phone.setdefault(entry.phone, [])
            if entry.waitlist_id not in bucket:
                bucket.append(entry.waitlist_id)

    def get_waitlist(self, waitlist_id: str) -> WaitlistEntry | None:
        """Direct O(1) lookup by waitlist ID."""
        return self.waitlist_by_id.get(waitlist_id.upper())

    def waitlists_for_phone(self, normalized_phone: str, *, active_only: bool = True) -> list[WaitlistEntry]:
        """O(1) phone hash lookup + O(w) scan of only this phone's waitlist entries."""
        wids = self.waitlist_by_phone.get(normalized_phone, ())
        results = [self.waitlist_by_id[wid] for wid in wids if wid in self.waitlist_by_id]
        if active_only:
            results = [entry for entry in results if entry.status in ("waiting", "offered")]
        results.sort(key=lambda entry: (entry.starts_at, entry.waitlist_num))
        return results

    def find_phone_overlaps(
        self, normalized_phone: str, target_start: datetime, duration_minutes: int,
    ) -> tuple[list[ReservationRecord], list[WaitlistEntry]]:
        """Feature ④: Check same-day overlapping bookings/waitlists via phone hash table only.

        Time complexity: O(1) hash lookup + O(k + w) over this phone's own records.
        Two bookings overlap iff they are on the same date and |start1 - start2| < duration_minutes.
        """
        if not normalized_phone:
            return [], []
        threshold_seconds = duration_minutes * 60
        target_day = target_start.date()

        overlapping_bookings = [
            rec
            for rec in self.reservations_for_phone(normalized_phone, active_only=True)
            if rec.starts_at.date() == target_day
            and abs((rec.starts_at - target_start).total_seconds()) < threshold_seconds
        ]
        overlapping_waitlists = [
            entry
            for entry in self.waitlists_for_phone(normalized_phone, active_only=True)
            if entry.starts_at.date() == target_day
            and abs((entry.starts_at - target_start).total_seconds()) < threshold_seconds
        ]
        return overlapping_bookings, overlapping_waitlists

    def clear(self) -> None:
        self.reservations_by_id.clear()
        self.reservations_by_phone.clear()
        self.waitlist_by_id.clear()
        self.waitlist_by_phone.clear()
        self.active_holds_by_wid.clear()
        self.pending_duplicates.clear()
        self.pending_waitlist_offers.clear()
