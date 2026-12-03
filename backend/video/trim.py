"""Edit the cuts of a saved composition without copying its source identifiers."""
from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

from video.timeline import Timeline


class ShotTrim(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    shot: int = Field(ge=1)
    in_sec: float | None = Field(default=None, ge=0)
    duration_sec: float | None = Field(default=None, gt=0)
    volume: float | None = Field(default=None, ge=0, le=2)

    @model_validator(mode="after")
    def _has_change(self):
        if self.in_sec is None and self.duration_sec is None and self.volume is None:
            raise ValueError("Set in_sec, duration_sec or volume for the shot")
        return self


class CaptionTime(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    caption: int = Field(ge=1)
    from_sec: float = Field(ge=0)
    to_sec: float = Field(gt=0)


class SavedCutEdit(BaseModel):
    model_config = ConfigDict(extra="forbid")
    shot_trims: list[ShotTrim] = Field(default_factory=list, max_length=200)
    caption_times: list[CaptionTime] = Field(default_factory=list, max_length=500)
    remove_music: bool = False

    @model_validator(mode="after")
    def _has_edit(self):
        if not (self.shot_trims or self.caption_times or self.remove_music):
            raise ValueError("Specify a shot trim, caption time or music removal")
        return self

    def apply(self, saved: dict) -> Timeline:
        # Only numeric edit fields enter the saved material. A caller cannot
        # introduce media paths or overwrite any captions, ownership or credit.
        cut = Timeline.model_validate(saved)
        doc = cut.model_dump(mode="json")
        for collection, operations, key in (
            ("shots", self.shot_trims, "shot"), ("captions", self.caption_times, "caption"),
        ):
            changed = set()
            for op in operations:
                number = getattr(op, key)
                if number > len(doc[collection]) or number in changed:
                    raise ValueError(f"{key} {number} is missing or repeated")
                changed.add(number)
                doc[collection][number - 1].update(op.model_dump(exclude={key}, exclude_none=True))
        # Untouched captions follow their shot when preceding cuts move. An
        # editor can set absolute caption_times explicitly for new speech sync.
        new = Timeline.model_validate(doc)
        old_spans, new_spans = cut.shot_spans(), new.shot_spans()
        timed = {op.caption for op in self.caption_times}
        if old_spans == new_spans:
            return new
        for number, cue in enumerate(cut.captions, 1):
            if number in timed:
                continue
            parents = [(old, edited) for old, edited in zip(old_spans, new_spans)
                       if old and edited and old[0] <= cue.from_sec and cue.to_sec <= old[1]]
            shifts = {round(edited[0] - old[0], 6) for old, edited in parents}
            if not shifts:
                continue
            if len(shifts) > 1:
                raise ValueError(f"Set caption_times for caption {number}, which overlaps a changed transition")
            delta = shifts.pop()
            end = round(cue.to_sec + delta, 6)
            if all(end > edited[1] + 0.001 for _, edited in parents):
                raise ValueError(f"Set caption_times for caption {number}, which no longer fits its shot")
            doc["captions"][number - 1].update(from_sec=round(cue.from_sec + delta, 6), to_sec=end)
        return Timeline.model_validate(doc)
