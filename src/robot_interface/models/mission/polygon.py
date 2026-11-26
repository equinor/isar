from pydantic import BaseModel, Field, model_validator


class Position2D(BaseModel):
    x: float = Field(frozen=True)
    y: float = Field(frozen=True)


class Polygon(BaseModel):
    zmin: float = Field(frozen=True)
    zmax: float = Field(frozen=True)
    positions: list[Position2D] = Field(default_factory=list, frozen=True)

    @model_validator(mode="after")
    def check_valid_z(self) -> Polygon:
        if self.zmin > self.zmax:
            raise ValueError("zmin cannot be greater than zmax")
        return self

    @model_validator(mode="after")
    def check_valid_polygon(self) -> Polygon:
        if len(self.positions) < 3:
            raise ValueError("A polygon must have at least 3 positions")
        return self
