"""Pydantic schemas for the Institutional Placement Cell API."""

from pydantic import BaseModel, Field


class InstitutionalSkillDemand(BaseModel):
    skill: str
    category: str = "General"
    demand: int = Field(default=0, description="Count of occurrences across active job requirements.")
    supply: int = Field(default=0, description="Count of occurrences across verified student profiles.")
    normalized_supply: float = Field(default=0.0, description="Supply normalized to total active job scale.")
    gap: float = Field(default=0.0, description="Skill gap = demand - normalized_supply.")
    demand_percentage: float = Field(default=0.0, description="Percentage of active jobs requiring this skill.")
    openings_count: int = Field(default=0, description="Total active openings requiring this skill.")
    yoy_growth: str = Field(default="", description="Year-over-year demand trend indicator.")
    recommended_for_roles: list[str] = Field(default_factory=list)


class InstitutionalDemandResponse(BaseModel):
    computation_method: str = Field(
        default="demand = count(active job_skills), supply = count(student_skills), normalized_supply = (supply / total_students) * total_jobs, gap = demand - normalized_supply",
        description="The deterministic methodology used to calculate skill demand and gaps.",
    )
    total_jobs_used: int = Field(description="Count of active jobs evaluated.")
    total_students_used: int = Field(description="Count of student profiles evaluated.")
    has_data: bool = Field(description="Whether live records exist to compute demand.")
    message: str | None = Field(default=None, description="Human-readable status or empty signal.")
    institution_name: str = "Campus Training & Placement Cell"
    placement_season: str = "2026-27"
    active_recruiting_partners: int = 0
    total_active_openings: int = 0
    top_demanded_skills: list[InstitutionalSkillDemand] = Field(default_factory=list)
    role_demand_breakdown: dict[str, float] = Field(default_factory=dict)
    curriculum_gap_recommendations: list[str] = Field(default_factory=list)
