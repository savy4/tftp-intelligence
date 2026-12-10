"""Deterministic topic/entity screening. Free, runs before any AI call."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field

DEFAULT_PATH = Path(__file__).resolve().parents[2] / "config" / "topics.yaml"


class TopicConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: int
    entities: dict[str, list[str]] = Field(default_factory=dict)
    topics: dict[str, list[str]] = Field(default_factory=dict)
    weak_topics: list[str] = Field(default_factory=list)


def _pattern(phrases: list[str]) -> re.Pattern[str]:
    alts = sorted((re.escape(p.lower()) for p in phrases), key=len, reverse=True)
    return re.compile(r"(?<![a-z0-9])(?:" + "|".join(alts) + r")(?![a-z0-9])")


@dataclass
class Screen:
    entities: list[str] = field(default_factory=list)
    topics: list[str] = field(default_factory=list)
    strong_topics: list[str] = field(default_factory=list)
    hits: int = 0

    @property
    def passes(self) -> bool:
        return bool(self.entities) or bool(self.strong_topics)


class Screener:
    def __init__(self, config: TopicConfig) -> None:
        self.config = config
        self._entities = {k: _pattern(v) for k, v in config.entities.items() if v}
        self._topics = {k: _pattern(v) for k, v in config.topics.items() if v}

    def screen(self, *texts: str | None) -> Screen:
        text = " ".join(t for t in texts if t).lower()
        result = Screen()
        for name, pat in self._entities.items():
            n = len(pat.findall(text))
            if n:
                result.entities.append(name)
                result.hits += n
        for name, pat in self._topics.items():
            n = len(pat.findall(text))
            if n:
                result.topics.append(name)
                result.hits += n
        result.strong_topics = [t for t in result.topics if t not in self.config.weak_topics]
        return result


def load_topics(path: Path = DEFAULT_PATH) -> TopicConfig:
    with path.open() as fh:
        return TopicConfig.model_validate(yaml.safe_load(fh))


@lru_cache(maxsize=1)
def default_screener() -> Screener:
    return Screener(load_topics())
