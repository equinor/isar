from pydantic import BaseModel, Field


class Position2d(BaseModel):
    x: float = Field(frozen=True)
    y: float = Field(frozen=True)
