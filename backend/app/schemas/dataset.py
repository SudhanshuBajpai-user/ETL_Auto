import math
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class DatasetMetadataRequest(BaseModel):

    model_config = ConfigDict(
        str_strip_whitespace=True,
        extra="forbid"
    )

    dataset_name: str = Field(
        min_length=2,
        max_length=100
    )

    description: str | None = Field(
        default=None,
        max_length=500
    )


class DatasetMetadataResponse(BaseModel):

    message: str
    dataset_name: str
    description: str | None = None


class UploadResponse(BaseModel):

    upload_id: str
    filename: str
    file_type: str
    size_bytes: int
    status: str
    uploaded_at: datetime


class WorksheetInfoResponse(BaseModel):

    upload_id: str
    sheets: list[str]
    active_sheet: str
    has_multiple_sheets: bool


class DatasetPreviewResponse(BaseModel):

    upload_id: str
    columns: list[str]
    total_columns: int
    preview: list[dict[str, Any]]
    limit: int
    returned_rows: int


class ColumnSchemaOverride(BaseModel):

    model_config = ConfigDict(extra="forbid")

    type: Literal["integer", "float", "string", "boolean"] | None = Field(
        default=None,
        description="Expected column data type. Omit to preserve the inferred type.",
    )

    required: bool | None = Field(
        default=None,
        description="Whether missing values should fail validation.",
    )

    min: float | None = Field(
        default=None,
        description="Minimum numeric value constraint (numeric columns only).",
    )

    max: float | None = Field(
        default=None,
        description="Maximum numeric value constraint (numeric columns only).",
    )

    @field_validator("min", "max", mode="before")
    @classmethod
    def validate_numeric_bound(cls, value: Any) -> float | None:
        if value is None:
            return None
        if isinstance(value, bool):
            raise ValueError("Bound must be a finite numeric value, not a boolean.")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Bound must be a finite numeric value.") from exc
        if not math.isfinite(number):
            raise ValueError("Bound must be a finite numeric value (NaN/Infinity are not allowed).")
        return number

    @model_validator(mode="after")
    def validate_bounds_and_type(self) -> "ColumnSchemaOverride":
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("min cannot exceed max.")
        if self.type in {"string", "boolean"} and (self.min is not None or self.max is not None):
            raise ValueError(
                f"min and max constraints are not supported for '{self.type}' columns."
            )
        return self


class OutlierConfig(BaseModel):

    model_config = ConfigDict(extra="forbid")

    iqr_multiplier: float = Field(
        default=1.5,
        description="Multiplier applied to IQR to compute lower/upper outlier fences (default: 1.5).",
    )

    zscore_threshold: float = Field(
        default=3.0,
        description="Absolute Z-score threshold above which a value is flagged (default: 3.0).",
    )

    modified_zscore_threshold: float = Field(
        default=3.5,
        description="Modified Z-score (MAD) threshold above which a value is flagged (default: 3.5).",
    )

    @field_validator(
        "iqr_multiplier",
        "zscore_threshold",
        "modified_zscore_threshold",
        mode="before",
    )
    @classmethod
    def validate_positive_finite(cls, value: Any) -> float:
        if isinstance(value, bool):
            raise ValueError("Outlier threshold must be a positive finite number, not a boolean.")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("Outlier threshold must be a positive finite number.") from exc
        if not math.isfinite(number):
            raise ValueError("Outlier threshold must be finite (NaN/Infinity are not allowed).")
        if number <= 0:
            raise ValueError("Outlier threshold must be greater than zero.")
        return number


SUPPORTED_CHART_TYPES = (
    "histogram",
    "box",
    "scatter",
    "bar",
    "pie",
    "correlation_heatmap",
)


def _validate_strict_int(value: Any, min_val: int, max_val: int, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer, not a boolean.")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{label} must be a whole integer.")
        value = int(value)
    if not isinstance(value, int):
        try:
            text = str(value).strip()
            if not text or not text.lstrip("-").isdigit():
                raise ValueError
            value = int(text)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label} must be an integer.") from exc
    if value < min_val or value > max_val:
        raise ValueError(f"{label} must be between {min_val} and {max_val}.")
    return value


class EDAConfig(BaseModel):

    model_config = ConfigDict(extra="forbid")

    enabled_charts: list[
        Literal[
            "histogram",
            "box",
            "scatter",
            "bar",
            "pie",
            "correlation_heatmap",
        ]
    ] = Field(
        default_factory=lambda: list(SUPPORTED_CHART_TYPES),
        description="List of chart types to generate.",
    )

    histogram_bins: int = Field(default=30, description="Number of histogram bins (1–200).")
    bar_top_n: int = Field(default=20, description="Maximum categories per bar chart (1–100).")
    pie_top_n: int = Field(default=8, description="Maximum categories per pie chart (2–50).")
    scatter_color_column: str | None = Field(
        default=None,
        description="Optional column name used to color scatter plot points.",
    )
    correlation_method: Literal["pearson", "spearman"] = Field(
        default="pearson",
        description="Correlation method used for the heatmap figure.",
    )

    @field_validator("enabled_charts")
    @classmethod
    def validate_unique_charts(cls, value: list[str]) -> list[str]:
        seen: set[str] = set()
        for chart in value:
            if chart in seen:
                raise ValueError(f"Duplicate chart type in enabled_charts: '{chart}'.")
            seen.add(chart)
        return value

    @field_validator("histogram_bins", mode="before")
    @classmethod
    def validate_histogram_bins(cls, value: Any) -> int:
        return _validate_strict_int(value, 1, 200, "histogram_bins")

    @field_validator("bar_top_n", mode="before")
    @classmethod
    def validate_bar_top_n(cls, value: Any) -> int:
        return _validate_strict_int(value, 1, 100, "bar_top_n")

    @field_validator("pie_top_n", mode="before")
    @classmethod
    def validate_pie_top_n(cls, value: Any) -> int:
        return _validate_strict_int(value, 2, 50, "pie_top_n")

    @field_validator("scatter_color_column")
    @classmethod
    def validate_scatter_color_column(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class AnalysisRequest(BaseModel):

    model_config = ConfigDict(extra="forbid")

    sheet_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
    )

    duplicate_keys: list[str] | None = Field(
        default=None,
        description="Optional list of column names to use for duplicate detection. "
                    "When omitted, all dataset columns are used for exact duplicate detection.",
    )

    schema_overrides: dict[str, ColumnSchemaOverride] | None = Field(
        default=None,
        description="Optional per-column schema and validation overrides.",
    )

    outlier_config: OutlierConfig | None = Field(
        default=None,
        description="Optional outlier detection thresholds (IQR multiplier, Z-score, Modified Z-score).",
    )

    eda_config: EDAConfig | None = Field(
        default=None,
        description="Optional visualization and EDA chart configuration.",
    )

    @field_validator("sheet_name")
    @classmethod
    def validate_sheet_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("sheet_name must not be empty.")
        return stripped

    @field_validator("duplicate_keys")
    @classmethod
    def validate_duplicate_keys(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if len(value) == 0:
            raise ValueError("duplicate_keys must contain at least one column name when provided.")

        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Each duplicate key must be a string column name.")
            name = item.strip()
            if not name:
                raise ValueError("Duplicate key column names must not be empty.")
            if name in seen:
                raise ValueError(f"Duplicate column name in duplicate_keys: '{name}'.")
            seen.add(name)
            cleaned.append(name)

        return cleaned

    @field_validator("schema_overrides")
    @classmethod
    def validate_schema_override_keys(
        cls, value: dict[str, ColumnSchemaOverride] | None
    ) -> dict[str, ColumnSchemaOverride] | None:
        if value is None:
            return None
        for column_name in value:
            if not isinstance(column_name, str) or not column_name.strip():
                raise ValueError("Schema override column names must be non-empty strings.")
        return value


class ValidationSummary(BaseModel):

    valid_count: int
    invalid_count: int
    invalid_records_preview: list[dict[str, Any]]


class EDASummary(BaseModel):

    statistics: dict[str, Any]
    correlations: dict[str, Any]
    chart_recommendations: list[dict[str, Any]]
    figure_ids: list[str] = Field(default_factory=list)
    figures: dict[str, Any] = Field(default_factory=dict)


class AnalysisResponse(BaseModel):

    model_config = ConfigDict(populate_by_name=True)

    upload_id: str
    dataset: dict[str, Any]
    inferred_schema: dict[str, str] | None = None
    schema_overrides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    outlier_config: dict[str, float] | None = None
    eda_config: dict[str, Any] | None = None
    sheet_name: str | None = None
    schema_info: dict[str, Any] = Field(alias="schema")
    validation: ValidationSummary
    profiling: dict[str, Any]
    duplicates: dict[str, Any]
    eda: EDASummary
    recommendations: list[dict[str, Any]]
    quality_report: dict[str, Any]


class MissingValueChoice(BaseModel):

    model_config = ConfigDict(extra="forbid")

    recommendation_id: str = Field(
        min_length=1,
        max_length=50,
        description="Recommendation ID for a missing_values recommendation (e.g., 'REC-001').",
    )

    strategy: Literal["mean", "median", "mode", "constant"] = Field(
        description="Imputation strategy to apply for the missing_values recommendation.",
    )

    value: Any | None = Field(
        default=None,
        description="Replacement value required when strategy is 'constant'.",
    )

    @field_validator("recommendation_id")
    @classmethod
    def validate_rec_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("recommendation_id must not be empty.")
        return stripped

    @model_validator(mode="after")
    def validate_constant_value(self) -> "MissingValueChoice":
        if self.strategy == "constant":
            if self.value is None:
                raise ValueError("A constant replacement value is required when strategy is 'constant'.")
            if isinstance(self.value, str) and not self.value.strip():
                raise ValueError("Constant replacement value must not be empty.")
        return self


class RecommendationChoice(BaseModel):

    model_config = ConfigDict(extra="forbid")

    recommendation_id: str = Field(
        min_length=1,
        max_length=50,
        description="Recommendation ID from analysis.json (e.g., 'REC-002').",
    )

    selected_action: str = Field(
        min_length=1,
        max_length=100,
        description="Action name from the recommendation's saved alternatives list.",
    )

    @field_validator("recommendation_id", "selected_action")
    @classmethod
    def validate_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("Field must not be empty.")
        return stripped


class CleanRequest(BaseModel):

    model_config = ConfigDict(extra="forbid")

    approved_recommendation_ids: list[str] = Field(
        default_factory=list,
        description="List of recommendation IDs approved by the user (e.g., ['REC-001', 'REC-003']).",
    )

    cleaning_choices: list[MissingValueChoice] = Field(
        default_factory=list,
        description="Optional per-recommendation imputation strategy overrides for missing_values recommendations.",
    )

    recommendation_choices: list[RecommendationChoice] = Field(
        default_factory=list,
        description="Optional alternative action selections resolved from each recommendation's saved alternatives.",
    )

    sheet_name: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        description="Optional Excel worksheet name (XLSX files only).",
    )

    @field_validator("approved_recommendation_ids")
    @classmethod
    def validate_recommendation_ids(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise ValueError("Each recommendation ID must be a string.")
            rec_id = item.strip()
            if not rec_id:
                raise ValueError("Recommendation IDs must not be empty.")
            if rec_id in seen:
                raise ValueError(f"Duplicate recommendation ID in request: '{rec_id}'.")
            seen.add(rec_id)
            cleaned.append(rec_id)
        return cleaned

    @field_validator("cleaning_choices")
    @classmethod
    def validate_unique_choices(cls, value: list[MissingValueChoice]) -> list[MissingValueChoice]:
        seen: set[str] = set()
        for choice in value:
            if choice.recommendation_id in seen:
                raise ValueError(
                    f"Duplicate cleaning choice for recommendation ID: '{choice.recommendation_id}'."
                )
            seen.add(choice.recommendation_id)
        return value

    @field_validator("recommendation_choices")
    @classmethod
    def validate_unique_recommendation_choices(
        cls, value: list[RecommendationChoice]
    ) -> list[RecommendationChoice]:
        seen: set[str] = set()
        for choice in value:
            if choice.recommendation_id in seen:
                raise ValueError(
                    f"Duplicate recommendation choice for recommendation ID: '{choice.recommendation_id}'."
                )
            seen.add(choice.recommendation_id)
        return value

    @model_validator(mode="after")
    def validate_at_least_one_action_and_no_conflicts(self) -> "CleanRequest":
        if (
            not self.approved_recommendation_ids
            and not self.cleaning_choices
            and not self.recommendation_choices
        ):
            raise ValueError(
                "Provide at least one recommendation ID in approved_recommendation_ids, "
                "cleaning_choices, or recommendation_choices."
            )

        imputation_ids = {choice.recommendation_id for choice in self.cleaning_choices}
        alt_ids = {choice.recommendation_id for choice in self.recommendation_choices}
        overlap = sorted(imputation_ids & alt_ids)
        if overlap:
            raise ValueError(
                f"Conflicting choices for recommendation ID(s): {', '.join(overlap)}. "
                "Do not supply the same ID in both cleaning_choices and recommendation_choices."
            )

        return self

    @field_validator("sheet_name")
    @classmethod
    def validate_sheet_name(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("sheet_name must not be empty.")
        return stripped


class CleanResponse(BaseModel):

    upload_id: str
    message: str
    original_filename: str
    cleaned_filename: str
    approved_recommendation_ids: list[str]
    original_records: int
    cleaned_records: int
    applied_transformations: list[dict[str, Any]]
    transformation_log: list[dict[str, Any]]
    comparison_status: str = "not_run"
    comparison: dict[str, Any] | None = None
    comparison_error: str | None = None


class JobSubmissionResponse(BaseModel):

    job_id: str
    upload_id: str
    job_type: str
    status: str
    created_at: str
    result_available: bool = False


class JobStatusResponse(BaseModel):

    job_id: str
    upload_id: str
    job_type: str
    status: str
    created_at: str
    started_at: str | None = None
    completed_at: str | None = None
    updated_at: str
    error_message: str | None = None
    error_code: int | None = None
    result_available: bool = False
