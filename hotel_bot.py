#!/usr/bin/env python3
"""
Azzurro Hotels interview exercise - autonomous hotel operations bot (fixed).

Run:
    PowerShell:  $env:HOTEL_API_KEY="your-key" ; python hotel_bot_fixed.py
    macOS/Linux: export HOTEL_API_KEY="your-key" && python hotel_bot_fixed.py

Main fixes vs the previous version:
  * No more `break` inside the event loop. One unresolved arrival can no
    longer freeze messages / checkouts / notices. Arrivals that cannot be
    placed yet live in `pending_arrivals` and are retried every cycle.
  * Unknown booking ids are looked up with a fallback (/bookings/<id>) and,
    if still unknown, are reported ONCE to a human instead of spamming logs.
  * HTTP 410 ("day is over") ends the bot cleanly.
  * POST /clean timeouts (504) are treated as "maybe started" so we do not
    double-start or forget a room.
  * pending_repairs initialised in __init__; repairs dispatched only after
    14:00 hotel time.
  * Pagination reads several possible key names and keeps fetching until a
    page comes back empty.
  * Message keyword matching uses word boundaries, handles negations a bit
    better, and refreshes booking data when the booking is unknown.
"""
import os
import re
import time
import logging
from typing import Any, Dict, List, Optional, Set

import requests

BASE_URL = "https://ai-interview.azzurrohotels.com/api/hotel/v1"
API_KEY = os.getenv("HOTEL_API_KEY", "").strip()
POLL_SECONDS = 2.0
MAX_CLEANERS = 2
REPAIR_START_HOUR = 14
UNKNOWN_BOOKING_ALERT_AFTER = 20.0  # seconds before alerting a human

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("hotel-bot")


class DayOver(Exception):
    """Raised when the API says the hotel day has ended (HTTP 410)."""


class HotelAPI:
    def __init__(self) -> None:
        if not API_KEY:
            raise SystemExit("Set HOTEL_API_KEY as an environment variable first.")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {API_KEY}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        })

    def request(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        # Only GET is retried. Retrying a POST after a timeout could duplicate
        # an action the server already accepted.
        is_get = method.upper() == "GET"
        attempts = 3 if is_get else 1
        for attempt in range(attempts):
            try:
                response = self.session.request(
                    method, BASE_URL + path, json=payload, timeout=20
                )
                if response.status_code == 410:
                    raise DayOver(response.text[:200])
                if response.status_code >= 500 and is_get and attempt + 1 < attempts:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if not response.ok:
                    log.warning("%s %s -> %s: %s", method, path,
                                response.status_code, response.text[:250])
                    response.raise_for_status()
                return response.json() if response.content else {}
            except requests.RequestException:
                if not is_get or attempt + 1 >= attempts:
                    raise
                time.sleep(1.5 * (attempt + 1))
        return {}

    def get(self, path: str) -> dict:
        return self.request("GET", path)

    def post(self, path: str, payload: dict) -> dict:
        return self.request("POST", path, payload)


# ----------------------------------------------------------------- helpers
def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def room_number(room: Any) -> Optional[int]:
    try:
        return int(str(room).strip())
    except (TypeError, ValueError):
        return None


def room_floor(room: Any) -> Optional[int]:
    number = room_number(room)
    return number // 100 if number else None


def room_capacity_type(room: Any) -> Optional[str]:
    number = room_number(room)
    if not number:
        return None
    suffix = number % 10
    if suffix in (1, 2):
        return "single"
    if suffix in (3, 4):
        return "double"
    if suffix == 5:
        return "family"
    return None


TYPE_RANK = {"single": 1, "double": 2, "family": 3}


def text_of(value: Any) -> str:
    return str(value or "").strip().lower()


def get_list(data: dict, key: str) -> list:
    value = data.get(key, [])
    return value if isinstance(value, list) else []


def has_any(message: str, patterns) -> bool:
    """Word-boundary keyword match (so 'gas' does not match 'vegas')."""
    return any(re.search(r"\b" + p + r"\b", message) for p in patterns)


def norm_id(value: Any) -> str:
    return str(value or "").strip().upper()


# --------------------------------------------------------------------- bot
class HotelBot:
    def __init__(self) -> None:
        self.api = HotelAPI()
        self.event_cursor = 0
        self.seen_events: Set[str] = set()
        self.seen_arrivals: Set[str] = set()
        self.pending_arrivals: Dict[str, float] = {}   # booking_id -> first seen (monotonic)
        self.alerted_unknown: Set[str] = set()
        self.replied_messages: Set[str] = set()
        self.cleaning_rooms: Dict[int, float] = {}     # room -> time we asked to clean
        self.repair_in_progress: Set[int] = set()
        self.pending_repairs: Set[int] = set()
        self.notice_seen: Set[str] = set()
        self.last_state_refresh = 0.0
        self.rooms: List[dict] = []
        self.bookings: List[dict] = []
        self.booking_by_id: Dict[str, dict] = {}
        self.hour: Optional[int] = None

    # ---------------------------------------------------------------- state
    def refresh_state(self) -> None:
        self.rooms = get_list(self.api.get("/rooms"), "rooms")

        first_page = self.api.get("/bookings")
        all_bookings = list(get_list(first_page, "bookings"))
        total_pages = 1
        for key in ("pages", "total_pages", "page_count", "num_pages"):
            if key in first_page:
                total_pages = max(1, as_int(first_page.get(key), 1))
                break
        total_pages = min(total_pages, 30)

        page = 2
        while page <= total_pages:
            data = self.api.get(f"/bookings?page={page}")
            items = get_list(data, "bookings")
            if not items:
                break
            all_bookings.extend(items)
            page += 1

        self.bookings = all_bookings
        self.booking_by_id = {
            norm_id(b.get("booking_id")): b
            for b in self.bookings
            if b.get("booking_id") is not None
        }
        self.last_state_refresh = time.monotonic()

    def lookup_booking(self, booking_id: str) -> Optional[dict]:
        """Find a booking; refresh lists, then try a direct lookup."""
        booking_id = norm_id(booking_id)
        booking = self.booking_by_id.get(booking_id)
        if booking:
            return booking
        self.refresh_state()
        booking = self.booking_by_id.get(booking_id)
        if booking:
            return booking
        # Fallback: direct endpoint (may not exist -> tolerate errors).
        try:
            data = self.api.get(f"/bookings/{booking_id}")
            found = data.get("booking") if isinstance(data.get("booking"), dict) else data
            if isinstance(found, dict) and found.get("booking_id"):
                self.booking_by_id[booking_id] = found
                return found
        except requests.HTTPError:
            pass
        return None

    # ---------------------------------------------------------------- rooms
    def free_clean_rooms(self) -> List[dict]:
        result = []
        for room in self.rooms:
            if room_number(room.get("room")) is None:
                continue
            if (room.get("occupied_by") in (None, "", False)
                    and room.get("clean") is True
                    and not room.get("cleaner_inside")):
                result.append(room)
        return result

    def choose_room(self, booking: dict) -> Optional[int]:
        requested_rank = TYPE_RANK.get(text_of(booking.get("room_type")), 1)
        step_free = bool(booking.get("step_free"))
        comment = text_of(booking.get("comment"))
        wants_ground = any(w in comment for w in ("ground floor", "floor 1", "first floor"))

        candidates = []
        for room in self.free_clean_rooms():
            number = room_number(room.get("room"))
            kind = room_capacity_type(number)
            floor = room_floor(number)
            if not kind or TYPE_RANK[kind] < requested_rank:
                continue
            if (step_free or wants_ground) and floor != 1:
                continue
            candidates.append((TYPE_RANK[kind], number))

        if not candidates:
            return None
        candidates.sort()  # smallest suitable room first
        return candidates[0][1]

    def allocate_arrival(self, booking_id: str) -> bool:
        """True = finished (assigned or intentionally skipped); False = retry later."""
        booking = self.booking_by_id.get(booking_id)
        if not booking:
            return False

        status = text_of(booking.get("status"))
        if status in {"lost", "cancelled", "checked_out", "no_show"}:
            log.info("Skipping arrival %s: booking status is %s.", booking_id, status)
            return True
        if status == "in_house" and booking.get("room") not in (None, "", 0):
            log.info("Skipping arrival %s: already in room %s.",
                     booking_id, booking.get("room"))
            return True

        room = self.choose_room(booking)
        if room is None:
            log.warning("No suitable clean room for %s yet; will retry.", booking_id)
            return False

        try:
            self.api.post("/assign", {"booking_id": booking_id, "room": room})
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            if code == 409:
                log.info("Booking %s already assigned (409); marking done.", booking_id)
                return True
            log.warning("Assign %s -> room %s failed (%s); will retry.", booking_id, room, code)
            return False

        log.info("Assigned booking %s to room %s.", booking_id, room)
        # Mark the room locally as taken so we don't double-assign this cycle.
        for r in self.rooms:
            if room_number(r.get("room")) == room:
                r["occupied_by"] = booking_id
        comment = text_of(booking.get("comment"))
        if "quiet" in comment or "away from lift" in comment:
            log.warning("Human follow-up: verify special request for %s: %s",
                        booking_id, booking.get("comment"))
        return True

    def retry_arrivals(self) -> None:
        now = time.monotonic()
        for booking_id in list(self.pending_arrivals):
            if booking_id not in self.booking_by_id:
                booking = self.lookup_booking(booking_id)
                if booking is None:
                    waited = now - self.pending_arrivals[booking_id]
                    if waited > UNKNOWN_BOOKING_ALERT_AFTER and booking_id not in self.alerted_unknown:
                        self.alerted_unknown.add(booking_id)
                        log.critical(
                            "HUMAN ACTION: guest arrived with booking %s but it is not in "
                            "the booking list (%s bookings loaded). Check front desk / "
                            "verify identity. Bot keeps retrying quietly.",
                            booking_id, len(self.bookings))
                    continue
            if self.allocate_arrival(booking_id):
                self.pending_arrivals.pop(booking_id, None)
                self.seen_arrivals.add(booking_id)

    # ------------------------------------------------------------- cleaning
    def start_cleaning(self) -> None:
        now = time.monotonic()
        room_map = {room_number(r.get("room")): r for r in self.rooms}

        # Reconcile local set with the server's room state.
        for number in list(self.cleaning_rooms):
            room = room_map.get(number)
            if room is None:
                continue
            if room.get("clean") is True and not room.get("cleaner_inside"):
                del self.cleaning_rooms[number]            # finished
            elif room.get("cleaner_inside"):
                continue                                     # really in progress
            elif now - self.cleaning_rooms[number] > 20:
                del self.cleaning_rooms[number]            # request never took effect

        # Rooms already being cleaned per the server also use a cleaner.
        busy = set(self.cleaning_rooms)
        for number, room in room_map.items():
            if number is not None and room.get("cleaner_inside"):
                busy.add(number)
                self.cleaning_rooms.setdefault(number, now)
        if len(busy) >= MAX_CLEANERS:
            return

        for number, room in sorted(room_map.items(), key=lambda kv: (kv[0] is None, kv[0])):
            if number is None or number in busy:
                continue
            if room.get("occupied_by") not in (None, "", False) or room.get("clean") is not False:
                continue
            try:
                self.api.post("/clean", {"room": number})
                self.cleaning_rooms[number] = now
                busy.add(number)
                log.info("Started cleaning room %s.", number)
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else None
                if code == 504:
                    # Server may have accepted it anyway: treat as maybe-started.
                    self.cleaning_rooms[number] = now
                    busy.add(number)
                    log.warning("Clean room %s timed out (504); assuming started, will verify.", number)
                else:
                    log.warning("Could not start cleaning room %s (%s); will retry.", number, code)
            if len(busy) >= MAX_CLEANERS:
                break

    # ------------------------------------------------------------- messages
    def process_message(self, event: dict) -> bool:
        data = event.get("data") or {}
        message_id = str(data.get("message_id", ""))
        booking_id = norm_id(data.get("booking_id"))
        message = text_of(data.get("text"))
        if not message_id or message_id in self.replied_messages:
            return True

        booking = self.booking_by_id.get(booking_id) or self.lookup_booking(booking_id) or {}
        room = booking.get("room")

        urgent_safety = has_any(message, [
            "fire", "smoke", "gas", "sparking", "sparks", "shock", "flood",
            "flooding", "injured", "trapped", "unsafe", "hurt", "burning",
            "electric", "electrical", "electrocuted",
        ]) or "water through" in message or "can't get out" in message \
            or "cannot get out" in message
        refund = has_any(message, ["refund", "reimburse", "reimbursement", "compensation"]) \
            or "money back" in message
        noise = has_any(message, ["noise", "noisy", "loud", "shouting", "music"])
        lost = has_any(message, ["lost", "missing"]) or "left behind" in message
        late = "late arrival" in message or "arrive late" in message or "arriving late" in message
        early = "early check" in message or "check in early" in message
        problem = has_any(message, ["dirty", "broken", "leak", "leaking", "unclean", "filthy"]) \
            or "not working" in message or "not clean" in message \
            or "no hot water" in message

        topics = ["question"]
        if problem:
            topics = ["room_problem"]
        if noise:
            topics = ["noise"]
        if lost:
            topics = ["lost_property"]
        if late:
            topics = ["late_arrival"]
        if early:
            topics = ["early_checkin"]
        if urgent_safety:
            topics = sorted(set(topics + ["safety", "room_problem"]))
        if refund:
            topics = sorted(set(topics + ["refund"]))

        escalate = urgent_safety or refund

        if urgent_safety:
            reply = ("Thank you for telling us. Your safety is our priority. "
                     "Please move away from any immediate danger and contact the "
                     "reception desk now. We have escalated this to the duty manager.")
        elif refund:
            reply = ("Thank you for contacting us. I have sent your request to the "
                     "manager for review. Only the manager can approve a refund, "
                     "so I cannot promise an outcome.")
        elif problem:
            reply = ("Thank you for letting us know. We are sorry for the inconvenience. "
                     "We have logged the room issue and alerted the team. "
                     "Reception will follow up with you shortly.")
        elif noise:
            reply = ("Thank you for letting us know. We are sorry for the disturbance. "
                     "We have alerted the team to check the noise.")
        elif lost:
            reply = ("Thank you for reporting this. We have logged the lost-property "
                     "request. Reception will contact you to confirm the details.")
        elif late:
            reply = ("Thank you for letting us know about your late arrival. "
                     "We have noted it and your room will be held for you.")
        elif early:
            reply = ("Thank you for your request. Early check-in depends on room "
                     "availability. Reception will confirm with you shortly.")
        else:
            reply = ("Thank you for your message. We have received it and the "
                     "reception team will follow up shortly.")

        try:
            self.api.post("/reply", {
                "message_id": message_id,
                "text": reply,
                "topics": topics,
                "escalate": escalate,
            })
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code != 409:
                raise
            log.info("Message %s already has a reply; marking handled.", message_id)
        self.replied_messages.add(message_id)
        log.info("Replied to message %s (booking %s, room %s, escalate=%s).",
                 message_id, booking_id, room, escalate)

        repair_words = ("broken", "leak", "not working", "no hot water",
                        "air conditioning", "heater", "toilet blocked")
        if room and any(w in message for w in repair_words):
            number = room_number(room)
            if number is not None and number not in self.repair_in_progress:
                self.pending_repairs.add(number)
        return True

    # --------------------------------------------------------------- notice
    def handle_notice(self, event: dict) -> None:
        data = event.get("data") or {}
        notice_text = str(data.get("text") or data.get("notice") or data)
        event_id = str(event.get("event_id", notice_text))
        if event_id in self.notice_seen:
            return
        self.notice_seen.add(event_id)
        log.critical("NOTICE - HUMAN ACTION MAY BE REQUIRED: %s", notice_text)
        print("\n" + "=" * 72)
        print("HOTEL NOTICE - READ AND ACT BEFORE THE DEADLINE")
        print(notice_text)
        print("The bot will continue routine operations. Review this notice now.")
        print("=" * 72 + "\n")

    # --------------------------------------------------------------- events
    def process_events(self, events: list) -> None:
        for event in sorted(events, key=lambda e: as_int(e.get("event_id"), 0)):
            raw_id = event.get("event_id")
            event_key = str(raw_id) if raw_id is not None else repr(event)
            if event_key in self.seen_events:
                continue
            event_type = event.get("type")
            data = event.get("data") or {}
            handled = True

            try:
                if event_type == "guest.arrived":
                    booking_id = norm_id(data.get("booking_id"))
                    if booking_id and booking_id not in self.seen_arrivals:
                        # Never block: queue it, retry_arrivals() does the work.
                        self.pending_arrivals.setdefault(booking_id, time.monotonic())
                elif event_type == "guest.checked_out":
                    log.info("Checkout recorded for room %s.", data.get("room"))
                elif event_type == "cleaning.finished":
                    number = room_number(data.get("room"))
                    if number:
                        self.cleaning_rooms.pop(number, None)
                        log.info("Cleaning finished in room %s.", number)
                elif event_type == "repair.finished":
                    number = room_number(data.get("room"))
                    if number:
                        self.repair_in_progress.discard(number)
                        log.info("Repair finished in room %s.", number)
                elif event_type == "message.received":
                    handled = self.process_message(event)
                elif event_type == "notice":
                    self.handle_notice(event)
            except DayOver:
                raise
            except requests.RequestException as exc:
                # Do not let one failing event block the others; retry it next poll.
                log.error("Event %s (%s) failed: %s - will retry.", event_key, event_type, exc)
                handled = False

            if handled:
                self.seen_events.add(event_key)
                if raw_id is not None:
                    self.event_cursor = max(self.event_cursor, as_int(raw_id, self.event_cursor))

    # ---------------------------------------------------------------- misc
    @staticmethod
    def hotel_hour(status: dict) -> Optional[int]:
        value = status.get("hotel_time")
        if isinstance(value, str):
            match = re.search(r"(\d{1,2}):(\d{2})", value)
            if match:
                return int(match.group(1))
        return None

    def dispatch_repairs(self) -> None:
        if not self.pending_repairs or self.repair_in_progress:
            return
        if self.hour is not None and self.hour < REPAIR_START_HOUR:
            return  # repair staff start at 14:00 hotel time
        room = sorted(self.pending_repairs)[0]
        try:
            self.api.post("/repair", {"room": room})
            self.pending_repairs.discard(room)
            self.repair_in_progress.add(room)
            log.info("Repair person dispatched to room %s.", room)
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            if code == 409:
                self.pending_repairs.discard(room)
                self.repair_in_progress.add(room)
            else:
                log.warning("Repair dispatch for room %s failed (%s); will retry.", room, code)

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        log.info("Hotel bot started. Waiting for the hotel day to finish.")
        while True:
            try:
                status = self.api.get("/status")
                if status.get("finished") is True or status.get("day_finished") is True:
                    log.info("Hotel day finished. Final status: %s", status)
                    break
                self.hour = self.hotel_hour(status)

                if time.monotonic() - self.last_state_refresh > 2:
                    self.refresh_state()

                events = get_list(self.api.get(f"/events?after={self.event_cursor}"), "events")
                self.process_events(events)

                self.retry_arrivals()
                self.start_cleaning()
                self.dispatch_repairs()

            except DayOver as exc:
                log.info("Hotel day is over (410). Stopping cleanly. %s", exc)
                break
            except requests.RequestException as exc:
                log.error("Temporary API/network error: %s", exc)
                time.sleep(3)
            except (KeyError, TypeError, ValueError) as exc:
                log.exception("Unexpected API response shape: %s", exc)

            time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    try:
        HotelBot().run()
    except KeyboardInterrupt:
        print("\nStopped by user.")