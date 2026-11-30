from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from .transitions import PublicationMode, Target


Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=16000)]
Identifier = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,100}$")]
# A free-form group name for related items, such as a campaign or a muster.
LABEL_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
Label = Annotated[str, StringConstraints(pattern=LABEL_PATTERN)]


class Payload(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Prerequisite(Payload):
    upstream_id: Identifier
    milestone: Target = Target.MERGED


class Intake(Payload):
    repository_id: Identifier
    goal: Text
    target: Target = Target.MERGED
    context_links: list[Text] = Field(default_factory=list, max_length=50)
    acceptance_criteria: list[Text] = Field(default_factory=list, max_length=50)
    target_branch: Text | None = None
    priority: Literal["low", "normal", "urgent"] = "normal"
    label: Label | None = None
    dependencies: list[Prerequisite] = Field(default_factory=list, max_length=100)
    publication_mode: PublicationMode = PublicationMode.READY

    @model_validator(mode="after")
    def publication_target(self):
        if self.target is Target.REPORT and self.publication_mode is PublicationMode.DRAFT:
            raise ValueError("Draft publication requires a PR target")
        return self
