"""Optional, producer-supplied token traces; never reconstructed from text."""
from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Mapping

from ._util import read_json

TOKEN_TRACE_ENV = "GHOSTLAB_TOKEN_TRACE_PATH"
TOKEN_TRACE_ARTIFACT = "token-trace.json"


@dataclass(frozen=True)
class TokenTrace:
    token_ids: list[int]
    logprobs: list[float]
    assistant_mask: list[bool]

    def __post_init__(self) -> None:
        if not all(isinstance(values, list) for values in
                   (self.token_ids, self.logprobs, self.assistant_mask)):
            raise ValueError("token_ids, logprobs, and assistant_mask must be arrays")
        if len(self.token_ids) != len(self.logprobs) or len(self.token_ids) != len(self.assistant_mask):
            raise ValueError("token_ids, logprobs, and assistant_mask must have equal lengths")
        if any(type(token) is not int or not 0 <= token <= 2**32 - 1 for token in self.token_ids):
            raise ValueError("token_ids must contain unsigned 32-bit integers")
        try:
            valid_logprobs = all(
                type(value) in (int, float) and math.isfinite(value) and value <= 0
                for value in self.logprobs
            )
        except OverflowError:
            valid_logprobs = False
        if not valid_logprobs:
            raise ValueError("logprobs must contain finite, non-positive numbers")
        if any(type(mask) is not bool for mask in self.assistant_mask):
            raise ValueError("assistant_mask must contain booleans")

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> "TokenTrace":
        if not isinstance(data, Mapping) or set(data) != {"token_ids", "logprobs", "assistant_mask"}:
            raise ValueError("a token trace needs exactly token_ids, logprobs, and assistant_mask")
        return cls(data["token_ids"], data["logprobs"], data["assistant_mask"])

    @classmethod
    def load(cls, path: str | Path) -> "TokenTrace":
        return cls.from_dict(read_json(Path(path)))
