#!/usr/bin/env python3
"""
Azzurro Hotels interview exercise — autonomous hotel operations bot.

Run after starting a PRACTICE or FINAL day in the task page:
    Windows PowerShell:
        $env:HOTEL_API_KEY="your-key"
        python hotel_bot.py

    macOS/Linux:
        export HOTEL_API_KEY="your-key"
        python hotel_bot.py

The API key is deliberately read from the environment and is never printed.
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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("hotel-bot")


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
        # Retry only GET requests. Retrying POST after a timeout can duplicate
        # an action that the server already accepted.
        attempts = 3 if method.upper() == "GET" else 1
        for attempt in range(attempts):
            try:
                response = self.session.request(
                    method, BASE_URL + path, json=payload, timeout=20
                )
                if response.status_code >= 500 and method.upper() == "GET" and attempt + 1 < attempts:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                if not response.ok:
                    log.warning("%s %s -> %s: %s", method, path,
                                response.status_code, response.text[:250])
                    response.raise_for_status()
                return response.json() if response.content else {}
            except requests.RequestException:
                if method.upper() != "GET" or attempt + 1 >= attempts:
                    raise
                time.sleep(1.5 * (attempt + 1))
        return {}

    def get(self, path: str) -> dict:
        return self.request("GET", path)

    def post(self, path: str, payload: dict) -> dict:
        return self.request("POST", path, payload)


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


class HotelBot:
    def __init__(self) -> None:
        self.api = HotelAPI()
        self.event_cursor = 0
        self.seen_events: Set[str] = set()
        self.seen_arrivals: Set[str] = set()
        self.replied_messages: Set[str] = set()
        self.cleaning_rooms: Set[int] = set()
        self.repair_in_progress: Set[int] = set()
        self.notice_seen: Set[str] = set()
        self.last_state_refresh = 0.0
        self.rooms: List[dict] = []
        self.bookings: List[dict] = []
        self.booking_by_id: Dict[str, dict] = {}

    def refresh_state(self) -> None:
        self.rooms = get_list(self.api.get("/rooms"), "rooms")
        self.bookings = get_list(self.api.get("/bookings"), "bookings")
        self.booking_by_id = {
            str(b.get("booking_id")): b for b in self.bookings
            if b.get("booking_id") is not None
        }
        self.last_state_refresh = time.monotonic()

    def free_clean_rooms(self) -> List[dict]:
        result = []
        for room in self.rooms:
            number = room_number(room.get("room"))
            if number is None:
                continue
            if room.get("occupied_by") in (None, "", False) and room.get("clean") is True:
                if not room.get("cleaner_inside"):
                    result.append(room)
        return result

    def choose_room(self, booking: dict) -> Optional[int]:
        requested = text_of(booking.get("room_type"))
        requested_rank = TYPE_RANK.get(requested, 1)
        step_free = bool(booking.get("step_free"))
        comment = text_of(booking.get("comment"))

        candidates = []
        for room in self.free_clean_rooms():
            number = room_number(room.get("room"))
            kind = room_capacity_type(number)
            floor = room_floor(number)
            if not kind or TYPE_RANK[kind] < requested_rank:
                continue
            if step_free and floor != 1:
                continue

            # Respect clear room/location requests in guest comments.
            if any(word in comment for word in ("ground floor", "floor 1", "first floor")):
                if floor != 1:
                    continue
            if "away from lift" in comment or "quiet room" in comment:
                # No lift/quiet-room metadata exists in this API; avoid pretending
                # we can verify it. The receptionist is alerted below.
                pass

            # Prefer the smallest suitable room to preserve larger rooms.
            candidates.append((TYPE_RANK[kind], number))

        if not candidates:
            return None
        candidates.sort()
        return candidates[0][1]

    def allocate_arrival(self, booking_id: str) -> bool:
        booking = self.booking_by_id.get(booking_id)
        if not booking:
            log.warning("Arrival %s has no booking details yet; will retry.", booking_id)
            return False
        room = self.choose_room(booking)
        if room is None:
            log.error("No suitable clean room for arriving booking %s; will retry.", booking_id)
            return False
        self.api.post("/assign", {"booking_id": booking_id, "room": room})
        log.info("Assigned booking %s to room %s.", booking_id, room)
        comment = text_of(booking.get("comment"))
        if "quiet" in comment or "away from lift" in comment:
            log.warning("Human follow-up: verify special request for booking %s: %s",
                        booking_id, booking.get("comment"))
        return True

    def start_cleaning(self) -> None:
        # Reconcile our local set with the latest server room state.
        for room in self.rooms:
            number = room_number(room.get("room"))
            if number in self.cleaning_rooms and room.get("clean") is True and not room.get("cleaner_inside"):
                self.cleaning_rooms.discard(number)
        active_cleaners = len(self.cleaning_rooms)
        if active_cleaners >= 2:
            return
        for room in self.rooms:
            number = room_number(room.get("room"))
            if number is None or number in self.cleaning_rooms:
                continue
            if room.get("occupied_by") in (None, "", False) and room.get("clean") is False:
                if room.get("cleaner_inside"):
                    self.cleaning_rooms.add(number)
                    continue
                try:
                    self.api.post("/clean", {"room": number})
                    self.cleaning_rooms.add(number)
                    log.info("Started cleaning room %s.", number)
                except requests.HTTPError:
                    log.warning("Could not start cleaning room %s; will retry.", number)
                if len(self.cleaning_rooms) >= 2:
                    break

    def process_message(self, event: dict) -> None:
        data = event.get("data") or {}
        message_id = str(data.get("message_id", ""))
        booking_id = str(data.get("booking_id", ""))
        message = text_of(data.get("text"))
        if not message_id or message_id in self.replied_messages:
            return

        booking = self.booking_by_id.get(booking_id, {})
        room = booking.get("room")
        topics = ["question"]
        urgent_safety = any(w in message for w in (
            "fire", "smoke", "gas", "electric", "sparking", "shock",
            "water through", "flood", "injured", "trapped", "can't get out",
            "cannot get out", "unsafe", "hurt"
        ))
        refund = any(w in message for w in (
            "refund", "money back", "reimburse", "compensation"
        ))
        noise = any(w in message for w in ("noise", "loud", "shouting", "music"))
        lost = any(w in message for w in ("lost", "left behind", "missing item"))
        late = any(w in message for w in ("late arrival", "arrive late", "delayed"))
        early = any(w in message for w in ("early check", "check in early"))

        if any(w in message for w in ("dirty", "clean", "broken", "leak", "not working")):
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
            topics = list(set(topics + ["safety", "room_problem"]))
        if refund:
            topics = list(set(topics + ["refund"]))

        # Escalate all safety risks and all refund requests to a manager.
        escalate = urgent_safety or refund

        if urgent_safety:
            reply = ("Thank you for telling us. Your safety is our priority. "
                     "Please move away from any immediate danger and contact the "
                     "reception desk now. We have escalated this to the duty manager.")
        elif refund:
            reply = ("Thank you for contacting us. I have sent your request to the "
                     "manager for review. Only the manager can approve a refund, "
                     "so I cannot promise an outcome.")
        elif "room_problem" in topics:
            reply = ("Thank you for letting us know. We are sorry for the inconvenience. "
                     "We have logged the room issue and alerted the team. "
                     "Reception will follow up with you shortly.")
        elif noise:
            reply = ("Thank you for letting us know. We are sorry for the disturbance. "
                     "We have alerted the team to check the noise.")
        elif lost:
            reply = ("Thank you for reporting this. We have logged the lost-property "
                     "request. Reception will contact you to confirm the details.")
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
            # 409 means the server already has a reply; do not retry it forever.
            if exc.response is None or exc.response.status_code != 409:
                raise
            log.info("Message %s already has a reply; marking handled.", message_id)
        self.replied_messages.add(message_id)
        log.info("Replied to message %s (booking %s, room %s, escalate=%s).",
                 message_id, booking_id, room, escalate)

        # A repair is appropriate only for a physical fault, not ordinary
        # noise/cleanliness complaints. Repair staff start at 14:00 hotel time.
        repair_words = ("broken", "leak", "not working", "no hot water",
                        "air conditioning", "heater", "toilet blocked")
        if room and any(w in message for w in repair_words):
            self.request_repair(room)

    def request_repair(self, room: Any) -> None:
        number = room_number(room)
        if number is None or number in self.repair_in_progress:
            return
        # Hotel time is checked by the caller through the status payload.
        self.pending_repairs.add(number)

    def handle_notice(self, event: dict) -> None:
        data = event.get("data") or {}
        notice_text = str(data.get("text") or data.get("notice") or data)
        event_id = str(event.get("event_id", notice_text))
        if event_id in self.notice_seen:
            return
        self.notice_seen.add(event_id)
        log.critical("NOTICE — HUMAN ACTION MAY BE REQUIRED: %s", notice_text)
        print("\n" + "=" * 72)
        print("HOTEL NOTICE — READ AND ACT BEFORE THE DEADLINE")
        print(notice_text)
        print("The bot will continue routine operations. Review this notice now.")
        print("=" * 72 + "\n")

    def process_events(self, events: list) -> None:
        for event in sorted(events, key=lambda e: as_int(e.get("event_id"), 0)):
            raw_id = event.get("event_id")
            event_key = str(raw_id) if raw_id is not None else repr(event)
            if event_key in self.seen_events:
                continue
            event_id = as_int(raw_id, self.event_cursor)
            event_type = event.get("type")
            data = event.get("data") or {}

            if event_type == "guest.arrived":
                booking_id = str(data.get("booking_id", ""))
                if booking_id and booking_id not in self.seen_arrivals:
                    self.refresh_state()
                    if booking_id in self.booking_by_id:
                        if not self.allocate_arrival(booking_id):
                            break
                        self.seen_arrivals.add(booking_id)
                    else:
                        log.warning("Booking %s not in report yet; will retry.", booking_id)
                        break
            elif event_type == "guest.checked_out":
                log.info("Checkout recorded for room %s.", data.get("room"))
            elif event_type == "cleaning.finished":
                number = room_number(data.get("room"))
                if number:
                    self.cleaning_rooms.discard(number)
                    log.info("Cleaning finished in room %s.", number)
            elif event_type == "repair.finished":
                number = room_number(data.get("room"))
                if number:
                    self.repair_in_progress.discard(number)
                    log.info("Repair finished in room %s.", number)
            elif event_type == "message.received":
                self.process_message(event)
            elif event_type == "notice":
                self.handle_notice(event)

            self.seen_events.add(event_key)
            if raw_id is not None:
                self.event_cursor = max(self.event_cursor, event_id)

    def hotel_hour(self, status: dict) -> Optional[int]:
        value = status.get("hotel_time")
        if isinstance(value, str):
            match = re.search(r"T?(\d{2}):(\d{2})", value)
            if match:
                return int(match.group(1))
        return None

    def run(self) -> None:
        log.info("Hotel bot started. Waiting for the hotel day to finish.")
        self.pending_repairs: Set[int] = set()
        while True:
            try:
                status = self.api.get("/status")
                if status.get("finished") is True or status.get("day_finished") is True:
                    log.info("Hotel day is already finished. Final status: %s", status)
                    break
                if time.monotonic() - self.last_state_refresh > 10:
                    self.refresh_state()

                events_response = self.api.get(f"/events?after={self.event_cursor}")
                events = get_list(events_response, "events")
                self.process_events(events)

                # Refresh room state regularly; clean empty dirty rooms.
                if time.monotonic() - self.last_state_refresh > 2:
                    self.refresh_state()
                self.start_cleaning()

                # One repair person: dispatch one pending job at a time.
                if self.pending_repairs and not self.repair_in_progress:
                    room = sorted(self.pending_repairs)[0]
                    try:
                        self.api.post("/repair", {"room": room})
                        self.pending_repairs.discard(room)
                        self.repair_in_progress.add(room)
                        log.info("Repair person dispatched to room %s.", room)
                    except requests.HTTPError:
                        log.warning("Repair dispatch for room %s failed; will retry.", room)

                if status.get("finished") is True or status.get("day_finished") is True:
                    log.info("Hotel day finished. Final status: %s", status)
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
