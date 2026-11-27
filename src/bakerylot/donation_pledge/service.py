from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from threading import Lock

from .contracts import Handover, RecordError, Rejection
from .analysis import plan, note_id


@dataclass(frozen=True, slots=True)
class Intake:
    records: tuple[Handover, ...]
    rejected: tuple[Rejection, ...]
    read_count: int

    @property
    def accepted_count(self) -> int:
        return len(self.records)

    def rejection_counts(self) -> dict[str, int]:
        return dict(sorted(Counter(item.reason for item in self.rejected).items()))

    def evidence(self) -> dict:
        return {
            "read": self.read_count,
            "accepted": self.accepted_count,
            "excluded": len(self.rejected),
            "reason_counts": self.rejection_counts(),
            "rejected": [item.evidence() for item in self.rejected],
        }


def inspect(documents: Iterable[Mapping]) -> Intake:
    accepted: list[Handover] = []
    refused: list[Rejection] = []
    read_count = 0
    for read_count, document in enumerate(documents, start=1):
        try:
            entry = Handover.parse(document)
        except RecordError as exc:
            raw_key = document.get('movement') if isinstance(document, Mapping) else None
            identifier = str(raw_key)[:140] if raw_key is not None else ""
            refused.append(Rejection(read_count, identifier, exc.field, exc.reason))
        else:
            accepted.append(entry)
    return Intake(tuple(accepted), tuple(refused), read_count)


def preview(candidates, *, day: int, pickup_min: int, capacity_yuan: int) -> dict:
    lines, exclusions = plan(candidates, pickup_min=pickup_min)
    total = sum(line["pledged"] for line in lines)
    return {
        "note": note_id(day, pickup_min, lines),
        "status": "待出单",
        "day": day,
        "pickup_min": pickup_min,
        "capacity_yuan": capacity_yuan,
        "total": total,
        "handed_total": 0,
        "outstanding_total": total,
        "lines": lines,
        "exclusions": exclusions,
    }


def summary(donation: dict) -> str:
    lots = len(donation["lines"])
    blocked = len(donation["exclusions"])
    if donation["status"] == "已确认":
        return f"承诺单 {donation['note']} 已确认，交接 {donation['handed_total']} 件"
    if donation["status"] == "已出单":
        return f"承诺单 {donation['note']} 待交接，可领 {donation['outstanding_total']} 件（{lots} 炉），{blocked} 炉不入单"
    return f"待出单，公益车到店可领 {donation['total']} 件（{lots} 炉），{blocked} 炉不入单"


def records(donation: dict) -> list[dict]:
    lines = [{"炉次": line["lot"], "柜台": line["station"], "商品": line["sku"], "可售": line["available"],
              "正价保留": line["sale_high"], "折价占用": line["markdown_held"], "承诺件数": line["pledged"],
              "已交接": line["handed"], "剩余可领": line["outstanding"]} for line in donation["lines"]]
    blocked = [{"炉次": item["lot"], "柜台": item["station"], "商品": item["sku"], "可售": item["available"],
                "正价保留": item["sale_high"], "折价占用": item["markdown_held"], "不入单原因": item["reason"]}
               for item in donation["exclusions"]]
    return lines + blocked


class PledgeBook:
    # 当班承诺单登记：同一业务日只出一张，重试不重复出单，已生效的一方照旧。

    def __init__(self):
        self._notes: dict[int, dict] = {}
        self._handovers: dict[str, dict[str, Handover]] = {}
        self._lock = Lock()
        self.version = 0

    def current(self, day: int) -> dict | None:
        return self._notes.get(day)

    def holds(self, day: int) -> dict[str, int]:
        note = self._notes.get(day)
        if note is None:
            return {}
        return {line["lot"]: line["pledged"] for line in note["lines"]}

    def issue(self, view: dict):
        with self._lock:
            existing = self._notes.get(view["day"])
            if existing is not None:
                return existing, False
            issued = {
                **view,
                "status": "已出单",
                "lines": [dict(line) for line in view["lines"]],
                "exclusions": [dict(item) for item in view["exclusions"]],
            }
            self._notes[view["day"]] = issued
            self._handovers[view["note"]] = {}
            self.version += 1
            return issued, True

    def confirm(self, note: str, *, posted_min: int) -> dict | None:
        with self._lock:
            current = next((item for item in self._notes.values() if item["note"] == note), None)
            if current is None:
                return None
            posted = self._handovers[note]
            for line in current["lines"]:
                movement = f"{note}:{line['lot']}"
                if movement not in posted:
                    posted[movement] = Handover(movement=movement, note=note, lot=line["lot"],
                                                units=line["pledged"], day=current["day"],
                                                posted_min=posted_min)
            handed = defaultdict(int)
            for movement in posted.values():
                handed[movement.lot] += movement.units
            lines = [{**line, "handed": handed[line["lot"]],
                      "outstanding": max(0, line["pledged"] - handed[line["lot"]])}
                     for line in current["lines"]]
            confirmed = {**current, "status": "已确认", "lines": lines,
                         "handed_total": sum(handed.values()),
                         "outstanding_total": sum(line["outstanding"] for line in lines)}
            if confirmed != current:
                self._notes[current["day"]] = confirmed
                self.version += 1
            return confirmed

    def clear(self):
        with self._lock:
            self._notes.clear()
            self._handovers.clear()
            self.version += 1
