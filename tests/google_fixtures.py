"""Shared synthetic test setup; callers retain their fixture scope and names."""

from __future__ import annotations

from healthcheck.google.contracts import GoogleSourceIdentity, GoogleSourceKind

FITBIT_DATASOURCE = (
    "users/me/dataSources/raw:com.google.heart_rate.bpm:com.fitbit.Fitbit:ABC123"
)


def _fitbit_identity(**overrides) -> GoogleSourceIdentity:
    values = {
        "source_kind": GoogleSourceKind.DATA_SOURCE,
        "source_instance_id": FITBIT_DATASOURCE,
        "data_source_name": FITBIT_DATASOURCE,
        "data_source_id": "raw:com.google.heart_rate.bpm:com.fitbit.Fitbit:ABC123",
        "platform": "fitbit",
        "recording_method": "automatic",
        "device_attributed": True,
        "device_code": "fitbit_air",
        "device_manufacturer": "Fitbit",
        "device_model": "Fitbit Air",
        "device_uid": "ABC123",
    }
    values.update(overrides)
    return GoogleSourceIdentity(**values)
