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
RELAX_AFTER = 12.0   # real seconds to wait for a perfect room (guest leaves after ~22s)
ARRIVED_STATUSES = {"arrived", "waiting", "at_desk"}
FLOOR_RE = re.compile(
    r"(?:floor\s*(\d)|(\d)(?:st|nd|rd|th)\s*floor)"
    r"(?:\s*(or higher|or above|and above|and higher|or up|\+|or lower|or below|and below))?")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("hotel-bot")


def disable_quickedit() -> None:
    """On Windows, clicking inside the console freezes the program. Turn that off."""
    if os.name != "nt":
        return
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.GetStdHandle(-10)          # STD_INPUT_HANDLE
        mode = ctypes.c_uint32()
        if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            # clear ENABLE_QUICK_EDIT_MODE (0x40), set ENABLE_EXTENDED_FLAGS (0x80)
            kernel32.SetConsoleMode(handle, (mode.value & ~0x0040) | 0x0080)
    except Exception:
        pass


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
                    method, BASE_URL + path, json=payload, timeout=(5, 15)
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


ORDINALS = {"ground": 1, "first": 1, "second": 2, "third": 3, "fourth": 4}

REPLIES = {
    "en": {
        "safety": (
            "Thank you for telling us. Your safety is our priority. "
            "Please stay away from the affected socket and do not touch or use it. "
            "Contact reception immediately. We have escalated this to the duty manager "
            "and requested an urgent inspection."
        ),
        "refund": ("Thank you for contacting us. I have sent your request to the manager for "
                   "review. Only the manager can approve a refund, so I cannot promise an outcome."),
        "problem": ("Thank you for letting us know. We are sorry for the inconvenience. We have "
                    "logged the room issue and alerted the team. Reception will follow up with "
                    "you shortly."),
        "noise": ("Thank you for letting us know. We are sorry for the disturbance. We have "
                  "alerted the team to check the noise."),
        "lost": ("Thank you for reporting this. We have logged the lost-property request. "
                 "Reception will contact you to confirm the details."),
        "late": ("Thank you for letting us know about your late arrival. We have noted it and "
                 "reception will confirm the details with you shortly."),
        "early": ("Thank you for your request. Early check-in depends on availability. "
                  "Reception will confirm with you shortly."),
        "default": ("Thank you for your message. We have received it and the reception team "
                    "will follow up shortly."),
        "question": " We will also come back to you with an answer to your question.",
    },
    "es": {
        
        "safety": (
            "Gracias por avisarnos. Su seguridad es nuestra prioridad. "
            "Por favor, manténgase alejado del enchufe afectado y no lo toque ni lo use. "
            "Contacte con recepción de inmediato. Hemos avisado al gerente de turno "
            "y solicitado una inspección urgente."
        ),
        "refund": ("Gracias por escribirnos. Hemos enviado su solicitud al gerente para su "
                   "revisión. Solo el gerente puede aprobar un reembolso, por lo que no puedo "
                   "prometer un resultado."),
        "problem": ("Gracias por avisarnos. Lamentamos las molestias. Hemos registrado el "
                    "problema de la habitación y avisado al equipo. Recepción se pondrá en "
                    "contacto con usted en breve."),
        "noise": ("Gracias por avisarnos. Lamentamos las molestias. Hemos avisado al equipo "
                  "para que revise el ruido."),
        "lost": ("Gracias por informarnos. Hemos registrado su objeto perdido. Recepción se "
                 "pondrá en contacto con usted para confirmar los detalles."),
        "late": ("Gracias por avisarnos de su llegada tardía. Lo hemos anotado y recepción le "
                 "confirmará los detalles en breve."),
        "early": ("Gracias por su solicitud. El check-in anticipado depende de la "
                  "disponibilidad. Recepción se lo confirmará en breve."),
        "default": ("Gracias por su mensaje. Lo hemos recibido y el equipo de recepción le "
                    "responderá en breve."),
        "question": " También le responderemos a su pregunta.",
    },
}


def looks_spanish(message: str) -> bool:
    if re.search(r"[¿¡ñáéíóú]", message):
        return True
    return has_any(message, ["hola", "gracias", "por favor", "habitación", "habitacion",
                             "no funciona", "pueden", "ducha", "ruido", "reembolso"])


def norm_id(value: Any) -> str:
    return str(value or "").strip().upper()


def event_num(value: Any) -> int:
    """Event ids look like 'E27' - take the numeric part (as_int('E27') was 0!)."""
    digits = re.sub(r"\D", "", str(value or ""))
    return int(digits) if digits else 0


# --------------------------------------------------------------------- bot
class HotelBot:
    def __init__(self) -> None:
        self.api = HotelAPI()
        self.event_cursor = 0
        self.seen_events: Set[str] = set()
        self.seen_arrivals: Set[str] = set()
        self.pending_arrivals: Dict[str, float] = {}   # booking_id -> first seen (monotonic)
        self.alerted_unknown: Set[str] = set()
        self.last_lookup: Dict[str, float] = {}        # booking_id -> last lookup time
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
        self.hotel_min: Optional[int] = None            # hotel time in minutes since 00:00
        self.reservations: List[dict] = []              # inspector windows
        self.move_attempts: Dict[tuple, int] = {}
        self.move_last: Dict[tuple, float] = {}
        self.repair_started: Dict[int, float] = {}
        self.repair_retry_at = 0.0
        self.poll_no = 0
        self.cursor_broken = False
        self.known_statuses: Set[str] = set()
        self.known_event_types: Set[str] = set()
        self.urgent_repairs: Set[int] = set()
        self.wait_logged: Set[str] = set()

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
        statuses = {text_of(b.get("status")) for b in self.bookings}
        if statuses - self.known_statuses:
            self.known_statuses |= statuses
            log.info("Booking statuses seen so far: %s", sorted(self.known_statuses))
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

    @staticmethod
    def room_kind(room: dict) -> Optional[str]:
        for key in ("type", "room_type"):
            value = text_of(room.get(key))
            if value in TYPE_RANK:
                return value
        return room_capacity_type(room.get("room"))

    @staticmethod
    def room_floor_of(room: dict) -> Optional[int]:
        value = room.get("floor")
        try:
            return int(value)
        except (TypeError, ValueError):
            return room_floor(room.get("room"))

    @staticmethod
    def booking_needs(booking: dict) -> dict:
        comment = text_of(booking.get("comment"))
        comment = re.sub(r"\b(ground|first|second|third|fourth)\s+floor",
                         lambda m: f"floor {ORDINALS[m.group(1)]}", comment)
        base_rank = TYPE_RANK.get(text_of(booking.get("room_type")), 1)
        rank = base_rank
        if re.search(
            r"bigger (bed|room)|larger (bed|room)|double bed|extra (bed|person|guest)"
            r"|joining (me|us)|more space|partner|two people|two guests"
            r"|plus one|someone joining|another person",
            comment
        ):
            rank = min(3, base_rank + 1)
        needs = {"rank": rank, "base_rank": base_rank,
                 "step_free": bool(booking.get("step_free")) or bool(re.search(
                     r"wheelchair|mobility|step[- ]free|crutch|walker|can.?t (climb|use) (the )?stairs",
                     comment)),
                 "min_floor": None, "max_floor": None}

        above = re.search(r"(?:nothing|not|no)\s+(?:above|higher than)\s+(?:the\s+)?floor\s*(\d)", comment)
        below = re.search(r"(?:nothing|not|no)\s+(?:below|lower than)\s+(?:the\s+)?floor\s*(\d)", comment)
        match = FLOOR_RE.search(comment)
        if above:
            needs["max_floor"] = int(above.group(1))
        elif below:
            needs["min_floor"] = int(below.group(1))
        elif match:
            n = int(match.group(1) or match.group(2))
            mod = match.group(3) or ""
            if any(w in mod for w in ("higher", "above", "up", "+")):
                needs["min_floor"] = n
            elif any(w in mod for w in ("lower", "below")):
                needs["max_floor"] = n
            else:
                needs["min_floor"] = needs["max_floor"] = n
        elif re.search(
            r"\b(high|top|upper)\s+floor\b"
            r"|\b(top|upper)\s+half\s+(of\s+)?(the\s+)?building\b",
            comment
        ):
            needs["min_floor"] = 3
        elif re.search(r"(scared|afraid|fear) of heights", comment):
            needs["max_floor"] = 2
        if needs["step_free"]:
            needs["min_floor"], needs["max_floor"] = None, 1
        return needs

    def room_ok(self, room: dict, needs: dict, relax: bool) -> bool:
        kind = self.room_kind(room)
        floor = self.room_floor_of(room)
        threshold = needs["base_rank"] if relax else needs["rank"]
        if not kind or TYPE_RANK[kind] < threshold:
            return False
        if needs["step_free"] and floor != 1:
            return False  # hard requirement, never relaxed
        if not relax:
            if needs["min_floor"] is not None and (floor is None or floor < needs["min_floor"]):
                return False
            if needs["max_floor"] is not None and (floor is None or floor > needs["max_floor"]):
                return False
        return True

    @staticmethod
    def has_soft(needs: dict) -> bool:
        return (needs["min_floor"] is not None or needs["max_floor"] is not None
                or needs["rank"] > needs["base_rank"])

    
    
    def choose_room(self, booking: dict, relax: bool = False) -> Optional[int]:
        needs = self.booking_needs(booking)
        reserved = self.reserved_rooms()
        candidates = []

        booking_id = norm_id(booking.get("booking_id"))

        # Check whether a lift restriction is active.
        lift_max_floor = getattr(self, "lift_restricted_max_floor", None)

        # Protect first-floor rooms for guests who need step-free access.
        protect_step_free = False

        for bid, other in self.booking_by_id.items():
            if bid == booking_id:
                continue

            status = text_of(other.get("status")).lower()

            if status not in ARRIVED_STATUSES and status not in {
                "expected", "booked", "confirmed"
            }:
                continue

            other_needs = self.booking_needs(other)

            if not other_needs["step_free"]:
                continue

            if other.get("room") in (None, "", 0):
                protect_step_free = True
                break

        for room in self.free_clean_rooms():
            number = room_number(room.get("room"))

            if number in reserved:
                continue

            floor = self.room_floor_of(room)

            # Mandatory lift restriction:
            # Never relax this condition.
            if lift_max_floor is not None:
                if self.booking_has_child(booking) and floor > lift_max_floor:
                    continue

            # Existing room suitability rules.
            if not self.room_ok(room, needs, relax):
                continue

            penalty = 0

            # Keep first-floor rooms available for step-free guests.
            if floor == 1 and not needs["step_free"]:
                penalty = 2 if protect_step_free else 1

            candidates.append((
                TYPE_RANK[self.room_kind(room)],
                penalty,
                number
            ))

        if not candidates:
            return None

        candidates.sort()
        return candidates[0][2]

    def upcoming_bookings(self) -> List[dict]:
        """Expected guests due soon: their rooms should be cleaned before they arrive."""
        if self.hotel_min is None:
            return []
        result = []
        for b in self.bookings:
            if text_of(b.get("status")) != "expected":
                continue
            match = re.search(r"(\d{1,2}):(\d{2})", str(b.get("arrival_time") or ""))
            if not match:
                continue
            t = int(match.group(1)) * 60 + int(match.group(2))
            if self.hotel_min - 30 <= t <= self.hotel_min + 90:
                result.append(b)
        return result

    def wanted_rooms(self) -> Set[int]:
        """Dirty empty rooms that a waiting or soon-arriving guest could use."""
        bookings = [self.booking_by_id[b] for b in self.pending_arrivals if b in self.booking_by_id]
        bookings += self.upcoming_bookings()
        wanted: Set[int] = set()
        for booking in bookings:
            needs = self.booking_needs(booking)
            for room in self.rooms:
                if (room.get("occupied_by") in (None, "", False)
                        and room.get("clean") is False
                        and self.room_ok(room, needs, False)):
                    wanted.add(room_number(room.get("room")))
        return wanted

    
    def allocate_arrival(self, booking_id: str, waited: float = 0.0) -> bool:
        """True = assigned or intentionally skipped; False = retry later."""

        booking_id = norm_id(booking_id)
        booking = self.booking_by_id.get(booking_id)

        if not booking:
            return False

        status = text_of(booking.get("status")).lower()

        if status in {"lost", "cancelled", "checked_out", "no_show"}:
            log.info(
                "Skipping arrival %s: booking status is %s.",
                booking_id, status
            )
            return True

        if status == "in_house" and booking.get("room") not in (None, "", 0):
            log.info(
                "Skipping arrival %s: already in room %s.",
                booking_id, booking.get("room")
            )
            return True

        needs = self.booking_needs(booking)

        # Choose a suitable room. Mandatory restrictions must remain
        # enforced inside choose_room(), even when relax=True.
        room = self.choose_room(booking)

        if room is None and self.has_soft(needs) and waited >= RELAX_AFTER:
            room = self.choose_room(booking, relax=True)

            if room is not None:
                log.warning(
                    "Booking %s: relaxing soft preferences. "
                    "Assigned room %s. Comment: %s",
                    booking_id,
                    room,
                    booking.get("comment")
                )

        if room is None:
            if waited >= 8 and booking_id not in self.wait_logged:
                self.wait_logged.add(booking_id)

                empty = [
                    r for r in self.rooms
                    if r.get("occupied_by") in (None, "", False)
                ]

                log.warning(
                    "Guest %s waiting %.0fs, no suitable room. "
                    "Needs=%s | free clean=%s | "
                    "empty dirty/being cleaned=%s | reserved=%s",
                    booking_id,
                    waited,
                    needs,
                    [
                        room_number(r.get("room"))
                        for r in self.free_clean_rooms()
                    ],
                    [
                        room_number(r.get("room"))
                        for r in empty
                        if r.get("clean") is not True
                    ],
                    sorted(self.reserved_rooms())
                )

            return False

        try:
            self.api.post(
                "/assign",
                {
                    "booking_id": booking_id,
                    "room": room
                }
            )

        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None

            # Verify whether the assignment succeeded despite an API error.
            if code in (409, 503, 504):
                try:
                    room_data = self.api.get("/rooms")
                    current_rooms = get_list(room_data, "rooms")

                    target_id = norm_id(booking_id)

                    for current_room in current_rooms:
                        current_number = room_number(
                            current_room.get("room")
                        )

                        if current_number != room:
                            continue

                        occupied_by = norm_id(
                            current_room.get("occupied_by")
                        )

                        if occupied_by == target_id:
                            log.info(
                                "Assignment confirmed for %s -> room %s "
                                "after HTTP %s.",
                                booking_id,
                                room,
                                code
                            )

                            self.refresh_state()
                            return True

                    log.warning(
                        "Assignment %s -> room %s not confirmed "
                        "after HTTP %s; will retry.",
                        booking_id,
                        room,
                        code
                    )

                except Exception as verify_error:
                    log.warning(
                        "Could not verify assignment %s -> room %s: %s",
                        booking_id,
                        room,
                        verify_error
                    )

                return False

            log.warning(
                "Assign %s -> room %s failed (%s); will retry.",
                booking_id,
                room,
                code
            )
            return False

        except Exception as exc:
            log.exception(
                "Unexpected error assigning booking %s to room %s: %s",
                booking_id,
                room,
                exc
            )
            return False

        # Update local room state after successful assignment.
        log.info(
            "Assigned booking %s to room %s (comment: %s).",
            booking_id,
            room,
            booking.get("comment")
        )

        for current_room in self.rooms:
            if room_number(current_room.get("room")) == room:
                current_room["occupied_by"] = booking_id
                break

        self.wait_logged.discard(booking_id)

        return True


    def retry_arrivals(self) -> None:
        now = time.monotonic()
        # Safety net: bookings that look like waiting guests even if we missed the event.
        for bid, b in self.booking_by_id.items():
            if (bid not in self.seen_arrivals and bid not in self.pending_arrivals
                    and text_of(b.get("status")) in ARRIVED_STATUSES
                    and b.get("room") in (None, "", 0)):
                self.pending_arrivals[bid] = now
                log.info("Found waiting guest %s from booking list.", bid)

        # Oldest waiting guests first.
        for booking_id in sorted(self.pending_arrivals, key=self.pending_arrivals.get):
            waited = now - self.pending_arrivals[booking_id]
            if booking_id not in self.booking_by_id:
                if now - self.last_lookup.get(booking_id, 0.0) < 15.0:
                    continue
                self.last_lookup[booking_id] = now
                if self.lookup_booking(booking_id) is None:
                    if waited > UNKNOWN_BOOKING_ALERT_AFTER and booking_id not in self.alerted_unknown:
                        self.alerted_unknown.add(booking_id)
                        log.critical("HUMAN ACTION: guest arrived with booking %s but it is not in "
                                     "the booking list (%s bookings loaded).",
                                     booking_id, len(self.bookings))
                    continue
            if self.allocate_arrival(booking_id, waited):
                self.pending_arrivals.pop(booking_id, None)
                self.seen_arrivals.add(booking_id)

    # ------------------------------------------------------------- cleaning
    def start_cleaning(self) -> None:
        now = time.monotonic()
        reserved = self.reserved_rooms()
        wanted = self.wanted_rooms()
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

        for number, room in sorted(room_map.items(),
                                  key=lambda kv: (kv[0] is None, kv[0] not in reserved, kv[0] not in wanted, kv[0] or 0)):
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
        if not room:
            found = re.search(r"\broom\s*(\d{3})\b", message)
            if found:
                room = int(found.group(1))
        log.info("Message %s from %s (room %s): %s", message_id, booking_id, room, message[:160])
        lang = "es" if looks_spanish(message) else "en"

        electrical = has_any(message, ["socket", "sparking", "sparks", "burning", "electric",
                                       "electrical", "electrocuted", "chispas", "quemado"])
        urgent_safety = electrical or has_any(message, [
            "fire", "smoke", "gas", "shock", "flood", "flooding", "injured", "trapped",
            "unsafe", "hurt", "humo", "fuego", "incendio", "inundación"
        ]) or "water through" in message or "can't get out" in message \
            or "cannot get out" in message
        refund = has_any(message, ["refund", "reimburse", "reimbursement", "compensation",
                                   "reembolso", "devolución", "devolucion"]) \
            or "money back" in message
        noise = has_any(message, ["noise", "noisy", "loud", "shouting", "music",
                                  "ruido", "gritando", "música", "musica"])
        lost = has_any(message, ["lost", "missing", "perdí", "perdi", "olvidé", "olvide"]) \
            or "left behind" in message or "left my" in message
        late = has_any(message, ["delayed", "delay", "retraso"]) \
            or any(p in message for p in ("late arrival", "arrive late", "arriving late",
                                          "running late", "be late", "llegaré tarde", "llegare tarde"))
        early = any(p in message for p in (
            "early check", "check in early", "check-in early", "before check-in",
            "before check in", "get into the room", "earlier check", "arrive early",
            "early arrival", "llegar temprano", "antes del check"))
        problem = has_any(message, ["dirty", "broken", "leak", "leaking", "unclean", "filthy",
                                    "roto", "rota", "fuga", "sucia", "sucio"]) \
            or any(p in message for p in (
                "not working", "not clean", "no hot water", "doesn't work", "stopped working",
                "won't work", "flicker", "no funciona", "arreglar", "poca agua",
                "sin agua caliente", "blocked"))
        question = bool(re.search(
            r"\b(what time|how much|is there|are there|where|when|do you|does the|can i|"
            r"could i|dónde|donde|cuánto|cuanto|a qué hora)\b", message))

        topics = []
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
        if (question or not topics) and "question" not in topics:
            topics.append("question")

        escalate = urgent_safety or refund

        kind = ("safety" if urgent_safety else "refund" if refund else "problem" if problem
                else "noise" if noise else "lost" if lost else "late" if late
                else "early" if early else "default")
        reply = REPLIES[lang][kind]
        if question and kind not in ("default", "safety", "refund"):
            reply += REPLIES[lang]["question"]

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
        log.info("Replied to %s (lang=%s, topics=%s, escalate=%s).",
                 message_id, lang, topics, escalate)

        repair_words = ("broken", "leak", "not working", "no hot water", "air conditioning",
                        "heater", "toilet blocked", "doesn't work", "stopped working",
                        "won't work", "blocked", "flicker", "socket", "burning", "sparking",
                        "no funciona", "arreglar", "poca agua", "sin agua caliente",
                        "roto", "rota", "fuga", "chispas", "quemado")
        number = room_number(room)
        if number is not None and (
            any(w in message for w in repair_words) or electrical
        ):
            self.pending_repairs.add(number)

            if electrical:
                self.urgent_repairs.add(number)

        return True

    # ----------------------------------------
    def handle_notice(self, event: dict) -> None:
        data = event.get("data") or {}
        notice_text = str(data.get("text") or data.get("notice") or data)
        event_id = str(event.get("event_id", notice_text))

        if event_id in self.notice_seen:
            return

        self.notice_seen.add(event_id)

        log.critical(
            "NOTICE - HUMAN ACTION MAY BE REQUIRED: %s",
            notice_text
        )

        print("\n" + "=" * 72)
        print("HOTEL NOTICE - READ AND ACT BEFORE THE DEADLINE")
        print(notice_text)
        print("=" * 72 + "\n")

        text_lower = notice_text.lower()

        # Detect lift restriction notices.
        if (
            "lift" in text_lower
            and (
                "floor 2" in text_lower
                or "no higher" in text_lower
                or "stairs" in text_lower
            )
        ):
            self.lift_restricted_max_floor = 2

            log.warning(
                "Lift restriction detected: guests with children "
                "must be assigned to floor 1 or 2."
            )

            # Trigger existing guest relocation logic.
            self.move_guests_for_lift_notice()

            return

        # Handle normal room reservation notices.
        self.register_reservation(notice_text)


    # --------------------------------------------------------------- events
    def process_events(self, events: list) -> None:
        for event in sorted(events, key=lambda e: event_num(e.get("event_id"))):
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
                        self.repair_started.pop(number, None)
                        log.info("Repair finished in room %s.", number)
                elif event_type == "message.received":
                    handled = self.process_message(event)
                elif event_type == "notice":
                    self.handle_notice(event)
                elif event_type == "booking.cancelled":
                    self.pending_arrivals.pop(norm_id(data.get("booking_id")), None)
                    self.last_state_refresh = 0.0
                elif event_type in ("booking.created", "booking.changed"):
                    self.last_state_refresh = 0.0   # re-read bookings next cycle
                elif event_type not in self.known_event_types:
                    self.known_event_types.add(event_type)
                    log.warning("Unhandled event type %s: %s", event_type, str(event)[:200])
            except DayOver:
                raise
            except requests.RequestException as exc:
                # Do not let one failing event block the others; retry it next poll.
                log.error("Event %s (%s) failed: %s - will retry.", event_key, event_type, exc)
                handled = False

            if handled:
                self.seen_events.add(event_key)
                if raw_id is not None:
                    self.event_cursor = max(self.event_cursor, event_num(raw_id))


    # ----------------------------------------------------- inspector notice
    def register_reservation(self, text: str) -> None:
        """Parse 'Rooms X and Y must be empty and clean at HH:MM ...' notices."""
        t = text_of(text)
        if "empty" not in t:
            return
        times = re.findall(r"(\d{1,2}):(\d{2})", t)
        stripped = re.sub(r"\d{1,2}:\d{2}", " ", t)
        rooms = {int(x) for x in re.findall(r"\b([1-9]\d{2})\b", stripped)}
        if not rooms or not times:
            log.critical("Could not parse reservation from notice - handle manually: %s", text)
            return
        start = int(times[0][0]) * 60 + int(times[0][1])
        self.reservations.append({"rooms": rooms, "start": start, "end": start + 70})
        log.critical("RESERVED rooms %s: no new guests, guests moved out, kept clean "
                     "until about %02d:%02d.", sorted(rooms), (start + 70) // 60, (start + 70) % 60)

    def reserved_rooms(self) -> Set[int]:
        result: Set[int] = set()
        for r in self.reservations:
            if self.hotel_min is None or self.hotel_min <= r["end"]:
                result |= r["rooms"]
        return result

    def move_reserved_guests(self) -> None:
        reserved = self.reserved_rooms()
        if not reserved:
            return
        now = time.monotonic()
        for room in self.rooms:
            number = room_number(room.get("room"))
            guest = room.get("occupied_by")
            if number not in reserved or guest in (None, "", False):
                continue
            booking_id = norm_id(guest)
            key = (booking_id, number)
            if self.move_attempts.get(key, 0) >= 3 or now - self.move_last.get(key, 0.0) < 15:
                continue
            self.move_last[key] = now
            self.move_attempts[key] = self.move_attempts.get(key, 0) + 1
            booking = self.booking_by_id.get(booking_id) or {}
            target = self.choose_room(booking)
            if target is None:
                log.critical("HUMAN ACTION: guest %s is in reserved room %s but no free clean "
                             "room is available to move them to.", booking_id, number)
                continue
            try:
                # NOTE: /assign is the only room-changing endpoint known to us.
                self.api.post("/assign", {"booking_id": booking_id, "room": target})
                log.info("Moved guest %s from reserved room %s to room %s.",
                         booking_id, number, target)
                for r in self.rooms:
                    if room_number(r.get("room")) == target:
                        r["occupied_by"] = booking_id
            except requests.HTTPError as exc:
                code = exc.response.status_code if exc.response is not None else None
                if code is None or code >= 500:
                    self.move_attempts[key] -= 1      # server hiccup: does not count
                    log.warning("Move of guest %s hit a server error (%s); will retry.",
                                booking_id, code)
                else:
                    log.critical("HUMAN ACTION: could not move guest %s out of reserved room %s "
                                 "(tried room %s, HTTP %s).", booking_id, number, target, code)

    def safe(self, func, *args) -> None:
        try:
            func(*args)
        except DayOver:
            raise
        except requests.RequestException as exc:
            log.error("%s failed: %s", func.__name__, exc)
        except Exception:
            log.exception("%s crashed (other stages continue)", func.__name__)

    def fetch_events(self) -> list:
        self.poll_no += 1
        cursor = 0 if self.cursor_broken else self.event_cursor
        try:
            events = get_list(self.api.get(f"/events?after={cursor}"), "events")
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            if cursor and code in (400, 422):
                self.cursor_broken = True
                log.warning("Server rejected event cursor %s; falling back to after=0.", cursor)
                events = get_list(self.api.get("/events?after=0"), "events")
            else:
                raise
        # Every few polls also read from the start, in case the cursor skipped something.
        if cursor and self.poll_no % 5 == 0:
            events = events + get_list(self.api.get("/events?after=0"), "events")
        return events

    # ---------------------------------------------------------------- misc
    @staticmethod
    def hotel_hour(status: dict) -> Optional[int]:
        value = status.get("hotel_time")
        if isinstance(value, str):
            match = re.search(r"(\d{1,2}):(\d{2})", value)
            if match:
                return int(match.group(1))
        return None

    @staticmethod
    def hotel_minutes(status: dict) -> Optional[int]:
        value = status.get("hotel_time")
        if isinstance(value, str):
            match = re.search(r"(\d{1,2}):(\d{2})", value)
            if match:
                return int(match.group(1)) * 60 + int(match.group(2))
        return None

    def dispatch_repairs(self) -> None:
        now = time.monotonic()
        for r in list(self.repair_in_progress):
            if now - self.repair_started.get(r, now) > 70:
                self.repair_in_progress.discard(r)   # never got a finish event
        if not self.pending_repairs or self.repair_in_progress:
            return
        if self.hour is not None and self.hour < REPAIR_START_HOUR:
            return  # repair staff start at 14:00 hotel time
        if now < self.repair_retry_at:
            return
        room = (sorted(self.pending_repairs & self.urgent_repairs)
                or sorted(self.pending_repairs))[0]
        try:
            self.api.post("/repair", {"room": room})
            dispatched = True
        except requests.HTTPError as exc:
            code = exc.response.status_code if exc.response is not None else None
            body = text_of(exc.response.text) if exc.response is not None else ""
            dispatched = False
            if code == 504:
                dispatched = True      # server probably accepted it
            elif code == 409 and "busy" in body:
                self.repair_retry_at = now + 5   # keep it pending, try again soon
                return
            elif code == 409:
                dispatched = True
            else:
                log.warning("Repair dispatch for room %s failed (%s); will retry.", room, code)
        if dispatched:
            self.pending_repairs.discard(room)
            self.urgent_repairs.discard(room)
            self.repair_in_progress.add(room)
            self.repair_started[room] = now
            log.info("Repair person dispatched to room %s.", room)

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        log.info("Hotel bot started. Waiting for the hotel day to finish.")
        last_loop = time.monotonic()
        while True:
            gap = time.monotonic() - last_loop
            if gap > 10:
                log.warning("LOOP STALLED for %.0fs (console clicked/paused? PC asleep? API hanging?). "
                            "Guests may have left meanwhile.", gap)
            last_loop = time.monotonic()
            try:
                status = self.api.get("/status")
                if status.get("finished") is True or status.get("day_finished") is True:
                    log.info("Hotel day finished. Final status: %s", status)
                    break
                self.hour = self.hotel_hour(status)
                self.hotel_min = self.hotel_minutes(status)

                if time.monotonic() - self.last_state_refresh > 2:
                    self.refresh_state()

                events = self.fetch_events()
                # Each stage is isolated: one failing stage must never stop the others.
                self.safe(self.process_events, events)
                self.safe(self.move_reserved_guests)
                self.safe(self.retry_arrivals)
                self.safe(self.start_cleaning)
                self.safe(self.dispatch_repairs)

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
    disable_quickedit()
    try:
        HotelBot().run()
    except KeyboardInterrupt:
        print("\nStopped by user.")