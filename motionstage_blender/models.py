from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class RunMode(str, Enum):
    STOPPED = "stopped"
    LIVE = "live"
    RECORDING = "recording"


@dataclass(frozen=True)
class MappingDefinition:
    mapping_id: str
    source_output: str
    target_object_id: str
    target_object_name: str
    target_attribute: str
    source_device: str | None = None
    component_mask: tuple[int, ...] = ()
    remote_mapping_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "mapping_id": self.mapping_id,
            "source_output": self.source_output,
            "source_device": self.source_device,
            "target_object_id": self.target_object_id,
            "target_object_name": self.target_object_name,
            "target_attribute": self.target_attribute,
            "component_mask": list(self.component_mask),
            "remote_mapping_id": self.remote_mapping_id,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MappingDefinition":
        mask = payload.get("component_mask") or []
        target_object_id = payload.get("target_object_id")
        target_object_name = payload.get("target_object_name")
        # Backward compatibility for pre-id mappings persisted by older add-on versions.
        if target_object_id is None:
            target_object_id = payload.get("target_object") or ""
        if target_object_name is None:
            target_object_name = payload.get("target_object") or ""
        return cls(
            mapping_id=str(payload["mapping_id"]),
            source_output=str(payload["source_output"]),
            source_device=(
                str(payload["source_device"])
                if payload.get("source_device")
                else None
            ),
            target_object_id=str(target_object_id),
            target_object_name=str(target_object_name),
            target_attribute=str(payload["target_attribute"]),
            component_mask=tuple(int(part) for part in mask),
            remote_mapping_id=(
                str(payload["remote_mapping_id"])
                if payload.get("remote_mapping_id")
                else None
            ),
        )


@dataclass(frozen=True)
class TrackSample:
    timestamp_ns: int
    object_name: str
    attribute_name: str
    value: Any
    object_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "timestamp_ns": self.timestamp_ns,
            "object_name": self.object_name,
            "object_id": self.object_id,
            "attribute_name": self.attribute_name,
            "value": self.value,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "TrackSample":
        return cls(
            timestamp_ns=int(payload["timestamp_ns"]),
            object_name=str(payload["object_name"]),
            object_id=(
                str(payload["object_id"]).strip()
                if payload.get("object_id") is not None and str(payload.get("object_id")).strip()
                else None
            ),
            attribute_name=str(payload["attribute_name"]),
            value=payload.get("value"),
        )


@dataclass
class MotionStageRun:
    name: str
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    mappings: list[MappingDefinition] = field(default_factory=list)
    samples: list[TrackSample] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "created_at": self.created_at,
            "mappings": [mapping.to_dict() for mapping in self.mappings],
            "samples": [sample.to_dict() for sample in self.samples],
            "metadata": self.metadata,
        }

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "MotionStageRun":
        mappings = [
            MappingDefinition.from_dict(mapping_payload)
            for mapping_payload in payload.get("mappings", [])
        ]
        samples = [
            TrackSample.from_dict(sample_payload)
            for sample_payload in payload.get("samples", [])
        ]
        return cls(
            name=str(payload["name"]),
            created_at=str(payload.get("created_at") or datetime.now(timezone.utc).isoformat()),
            mappings=mappings,
            samples=samples,
            metadata=dict(payload.get("metadata") or {}),
        )


@dataclass(frozen=True)
class KeyframePoint:
    frame: int
    object_name: str
    attribute_name: str
    value: Any


def parse_component_mask(mask_text: str) -> tuple[int, ...]:
    normalized = mask_text.strip()
    if not normalized:
        return ()

    indices: list[int] = []
    for chunk in normalized.split(","):
        part = chunk.strip()
        if not part:
            continue
        index = int(part)
        if index < 0:
            raise ValueError("component mask values must be >= 0")
        indices.append(index)
    return tuple(indices)
