import re
from typing import Literal
from urllib.parse import unquote
from pydantic import BaseModel, Field

from app.browser.actions import BrowserAction, NavigateAction, NewTabAction, PageObservation

_MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}

# Common aliases so "Bangalore" matches "Bengaluru" / "BLR" and "Jammu" matches "IXJ".
_LOCATION_ALIASES: dict[str, set[str]] = {
    "bangalore": {"bangalore", "bengaluru", "blr"},
    "bengaluru": {"bangalore", "bengaluru", "blr"},
    "jammu": {"jammu", "ixj"},
    "delhi": {"delhi", "new delhi", "del"},
    "new delhi": {"delhi", "new delhi", "del"},
    "mumbai": {"mumbai", "bombay", "bom"},
    "dubai": {"dubai", "dxb"},
    "chennai": {"chennai", "maa"},
    "hyderabad": {"hyderabad", "hyd"},
    "kolkata": {"kolkata", "ccu"},
    "pune": {"pune", "pnq"},
    "goa": {"goa", "goi", "gox"},
}

ConstraintKind = Literal["date", "location", "text", "number", "time_after", "url_contains"]
TaskType = Literal[
    "flight_search",
    "product_comparison",
    "job_search",
    "form_fill",
    "email_draft",
    "research",
]


class Constraint(BaseModel):
    name: str
    value: str
    kind: ConstraintKind
    required: bool = True


class TaskObjective(BaseModel):
    raw_objective: str
    task_type: TaskType = "research"
    constraints: list[Constraint] = Field(default_factory=list)
    ambiguities: list[str] = Field(default_factory=list)

    def get(self, name: str) -> str | None:
        for c in self.constraints:
            if c.name == name:
                return c.value
        return None


class ObjectiveValidationResult(BaseModel):
    satisfied: bool
    matched: list[str] = Field(default_factory=list)
    mismatches: list[str] = Field(default_factory=list)
    needs_clarification: bool = False
    clarification_questions: list[str] = Field(default_factory=list)


def _extract_iso_dates(text: str) -> list[str]:
    """Extract normalized YYYY-MM-DD dates from free text or URLs."""
    found: list[str] = []

    # 1. Explicit ISO YYYY-MM-DD
    for y, m, d in re.findall(r"\b(20\d{2})-(\d{1,2})-(\d{1,2})\b", text):
        mi, di = int(m), int(d)
        if 1 <= mi <= 12 and 1 <= di <= 31:
            iso = f"{int(y):04d}-{mi:02d}-{di:02d}"
            if iso not in found:
                found.append(iso)

    # 2. "1 January 2027" / "7th Jan 2027"
    month_pat = "|".join(_MONTHS.keys())
    for d, mon, y in re.findall(
        rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({month_pat})\.?,?\s+(20\d{{2}})\b",
        text,
        flags=re.IGNORECASE,
    ):
        mi = _MONTHS[mon.lower()]
        di = int(d)
        if 1 <= di <= 31:
            iso = f"{int(y):04d}-{mi:02d}-{di:02d}"
            if iso not in found:
                found.append(iso)

    # 3. "January 1, 2027" / "Jan 7 2027"
    for mon, d, y in re.findall(
        rf"\b({month_pat})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(20\d{{2}})\b",
        text,
        flags=re.IGNORECASE,
    ):
        mi = _MONTHS[mon.lower()]
        di = int(d)
        if 1 <= di <= 31:
            iso = f"{int(y):04d}-{mi:02d}-{di:02d}"
            if iso not in found:
                found.append(iso)

    return found


def _classify_task_type(lower: str) -> TaskType:
    if any(w in lower for w in ("flight", "airline", "fly ", "airport", "round trip", "one way")):
        return "flight_search"
    if any(w in lower for w in ("draft an email", "compose email", "send email", "email to")):
        return "email_draft"
    if any(w in lower for w in ("intern", "internship", "job ", "hiring", "career")):
        return "job_search"
    if any(w in lower for w in ("fill out", "fill the form", "apply for", "application form")):
        return "form_fill"
    if any(w in lower for w in ("compare price", "compare the price", "cheapest ", "lowest price")):
        return "product_comparison"
    return "research"


def _location_terms(value: str) -> set[str]:
    norm = value.strip().lower()
    return _LOCATION_ALIASES.get(norm, {norm})


def _text_mentions_location(haystack: str, location: str) -> bool:
    low = haystack.lower()
    for term in _location_terms(location):
        if re.search(rf"\b{re.escape(term)}\b", low):
            return True
    return False


def extract_objective(raw_objective: str) -> TaskObjective:
    """Deterministically extract structured constraints and ambiguities from user text."""
    text = raw_objective.strip()
    lower = text.lower()
    task_type = _classify_task_type(lower)
    constraints: list[Constraint] = []
    ambiguities: list[str] = []

    # Origin / destination: "from Bangalore to Jammu ..."
    route_match = re.search(
        r"\bfrom\s+([A-Za-z][A-Za-z\s]{1,30}?)\s+to\s+([A-Za-z][A-Za-z\s]{1,30}?)(?=\s+(?:on|in|for|departing|after|before|next|this)\b|[,.;?!]|$)",
        text,
        flags=re.IGNORECASE,
    )
    if route_match:
        origin = route_match.group(1).strip()
        dest = route_match.group(2).strip()
        constraints.append(Constraint(name="origin", value=origin, kind="location"))
        constraints.append(Constraint(name="destination", value=dest, kind="location"))

    # Dates
    dates = _extract_iso_dates(text)
    if dates:
        constraints.append(Constraint(name="departure_date", value=dates[0], kind="date"))
        if len(dates) > 1:
            constraints.append(Constraint(name="return_date", value=dates[1], kind="date", required=False))

    # Departure time constraint: "after 4pm" / "after 16:00"
    time_match = re.search(r"\bafter\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b", lower)
    if time_match:
        hour = int(time_match.group(1))
        minute = int(time_match.group(2) or "0")
        ampm = time_match.group(3)
        if ampm == "pm" and hour < 12:
            hour += 12
        elif ampm == "am" and hour == 12:
            hour = 0
        constraints.append(Constraint(name="time_after", value=f"{hour:02d}:{minute:02d}", kind="time_after"))

    # Price ceiling: "under 5000" / "below ₹10,000"
    price_match = re.search(r"\b(?:under|below|less than)\s*(?:rs\.?|inr|₹|\$)?\s*([\d,]+)\b", lower)
    if price_match:
        constraints.append(
            Constraint(name="max_price", value=price_match.group(1).replace(",", ""), kind="number")
        )

    # Detect genuine ambiguities for flight searches
    if task_type == "flight_search":
        has_origin = any(c.name == "origin" for c in constraints)
        has_dest = any(c.name == "destination" for c in constraints)
        has_date = any(c.name == "departure_date" for c in constraints)
        if not has_origin:
            ambiguities.append("Which departure city/airport should I search from?")
        if not has_dest:
            ambiguities.append("Which destination city/airport do you want to fly to?")
        if not has_date and not re.search(r"\b(tomorrow|today|next\s+\w+)\b", lower):
            ambiguities.append("What exact travel date should I search for?")

    return TaskObjective(
        raw_objective=text,
        task_type=task_type,
        constraints=constraints,
        ambiguities=ambiguities,
    )


class ObjectiveValidator:
    """Validates actions and completion results against the preserved TaskObjective."""

    def validate_action(
        self,
        objective: TaskObjective,
        action: BrowserAction,
        observation: PageObservation | None = None,
    ) -> ObjectiveValidationResult:
        matched: list[str] = []
        mismatches: list[str] = []

        if isinstance(action, (NavigateAction, NewTabAction)) and action.url:
            decoded_url = unquote(action.url)
            expected_date = objective.get("departure_date")
            if expected_date:
                url_dates = _extract_iso_dates(decoded_url)
                if url_dates:
                    if expected_date in url_dates:
                        matched.append(f"URL date matches {expected_date}")
                    else:
                        mismatches.append(
                            f"Date mismatch in URL: requested {expected_date}, but URL contains {', '.join(url_dates)}."
                        )

        return ObjectiveValidationResult(
            satisfied=len(mismatches) == 0,
            matched=matched,
            mismatches=mismatches,
        )

    def validate_completion(
        self,
        objective: TaskObjective,
        *,
        current_url: str,
        final_answer: str,
        extracted_items: list[dict] | None = None,
        text_excerpt: str = "",
    ) -> ObjectiveValidationResult:
        matched: list[str] = []
        mismatches: list[str] = []
        decoded_url = unquote(current_url or "")
        combined_text = " ".join(
            [
                decoded_url,
                final_answer or "",
                " ".join(str(i) for i in (extracted_items or [])),
                text_excerpt or "",
            ]
        )

        # 1. Check required date preservation across URL and final answer
        expected_date = objective.get("departure_date")
        if expected_date:
            url_dates = _extract_iso_dates(decoded_url)
            answer_dates = _extract_iso_dates(final_answer or "")
            wrong_url_dates = [d for d in url_dates if d != expected_date]
            wrong_answer_dates = [d for d in answer_dates if d != expected_date]

            if wrong_url_dates and expected_date not in url_dates:
                mismatches.append(
                    f"Date mismatch: requested {expected_date}, but active URL has {', '.join(wrong_url_dates)}."
                )
            elif wrong_answer_dates and expected_date not in answer_dates:
                mismatches.append(
                    f"Date mismatch: requested {expected_date}, but final answer mentions {', '.join(wrong_answer_dates)}."
                )
            elif expected_date in url_dates or expected_date in answer_dates:
                matched.append(f"departure_date={expected_date}")
            else:
                mismatches.append(
                    f"Could not confirm requested date {expected_date} in the URL or final answer."
                )

        # 2. Check origin & destination preservation when required
        for field_name in ("origin", "destination"):
            expected_loc = objective.get(field_name)
            if expected_loc:
                if _text_mentions_location(combined_text, expected_loc):
                    matched.append(f"{field_name}={expected_loc}")
                else:
                    mismatches.append(
                        f"Missing required {field_name} '{expected_loc}' in URL or extracted results."
                    )

        # 3. Ensure concrete price/currency data exists when the objective asks for prices/options.
        wants_prices = bool(
            re.search(r"\b(cheap|cheapest|price|prices|fare|fares|cost|compare|lowest|budget)\b", objective.raw_objective, re.IGNORECASE)
        )
        if objective.task_type in {"flight_search", "product_comparison"} and wants_prices:
            has_price_or_number = bool(
                re.search(
                    r"(?:₹|rs\.?|inr|\$|€|£|usd)\s*[\d,]+|[\d,]+\s*(?:inr|rs\.?|usd|eur)",
                    final_answer or "",
                    re.IGNORECASE,
                )
            )
            if not has_price_or_number:
                mismatches.append(
                    "Final answer does not include any concrete prices or currency amounts from the page."
                )
            else:
                matched.append("concrete_numeric_results_present")

        return ObjectiveValidationResult(
            satisfied=len(mismatches) == 0,
            matched=matched,
            mismatches=mismatches,
            needs_clarification=bool(objective.ambiguities),
            clarification_questions=list(objective.ambiguities),
        )
