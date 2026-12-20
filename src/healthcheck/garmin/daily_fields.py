"""Small field allowlist from the verified completed-day original."""

from math import isfinite

_DAILY = {"stress": "averageStressLevel", "peak": "maxStressLevel", "oxygen": "averageSpo2",
          "wake": "bodyBatteryAtWakeTime"}


def _valid(key, value):
    if type(value) not in (int, float) or (type(value) is float and not isfinite(value)):
        return False
    if key == "breathing":
        return 0 < value < 2**31
    return (0 < value if key == "oxygen" else 0 <= value) and value <= 100


class SavedDailyFields:
    """Extract only four fields as the two Steps windows verify the same bytes."""

    def __init__(self):
        self.by_raw_id = {}

    def collect(self, raw_id, day, payload):
        if payload.get("date", day.isoformat()) != day.isoformat():
            return
        values = {key: payload[field] for key, field in _DAILY.items()
                  if _valid(key, payload.get(field))}
        if values:
            self.by_raw_id[raw_id] = values

    def select(self, packet, source_id):
        # A missing step count says nothing about the other fields. The verified
        # post-boundary acquisition, including the most recent correction, does.
        if packet.source_id != source_id or not packet.search_complete or packet.reason:
            return {}
        dates = {}
        for cell in packet.cells:
            latest = [item for item in cell.evidence if item.received_at == cell.latest_received_at]
            originals = {item.raw_payload_id for item in latest}
            if (cell.source_id == source_id and len(originals) == 1
                    and all(item.acquisition_proven for item in latest)):
                values = self.by_raw_id.get(originals.pop())
                if values:
                    dates[cell.calendar_date] = values
        return dates
