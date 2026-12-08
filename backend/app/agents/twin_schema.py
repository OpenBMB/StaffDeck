from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, Field, StringConstraints, model_validator

Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=160)]
Detail = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]
DocumentURL = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class TwinLocalMaterial(BaseModel):
    name: Label
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=262_144)]


class TwinLearningRequest(BaseModel):
    tenant_id: str
    files: list[TwinLocalMaterial] = Field(default_factory=list)
    feishu_urls: list[DocumentURL] = Field(default_factory=list)
    retained_local_titles: list[Label] | None = None
    discover_feishu: bool = False
    auto_sync_cloud: bool = False
    locale: Literal["zh-CN", "en-US"] = "zh-CN"


class TwinSource(BaseModel):
    kind: Literal["local", "feishu"]
    title: Label
    url: DocumentURL | None = None
    revision: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def check_source_url(self) -> TwinSource:
        if (self.kind == "feishu") != (self.url is not None):
            raise ValueError("Feishu references must include their document URL")
        return self


class TwinWorkProfile(BaseModel):
    focus: Detail
    habits: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    review_with_owner: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""


class TwinWorkflow(BaseModel):
    name: Label
    purpose: Detail
    steps: list[Detail] = Field(min_length=2, max_length=8)


class TwinSkill(BaseModel):
    name: Label
    purpose: Detail
    instructions: Detail


class TwinLearningContent(BaseModel):
    profile: TwinWorkProfile
    workflows: list[TwinWorkflow] = Field(default_factory=list, max_length=3)
    skills: list[TwinSkill] = Field(default_factory=list, max_length=4)

    @model_validator(mode="after")
    def check_unique_names(self) -> TwinLearningContent:
        for items in (self.workflows, self.skills):
            names = {item.name.casefold() for item in items}
            if len(names) != len(items):
                raise ValueError("Each SOP or skill must have a distinct name")
        return self


class TwinLearningDraft(TwinLearningContent):
    sources: list[TwinSource] = Field(min_length=1)
    based_on: str | None = None
    discover_feishu: bool = False
    locale: Literal["zh-CN", "en-US"] = "zh-CN"
    auto_sync_cloud: bool = False


class TwinSyncRequest(BaseModel):
    tenant_id: str
    draft: TwinLearningDraft


class TwinSharingRequest(BaseModel):
    tenant_id: str
    user_ids: list[str]


class TwinCloudSyncRequest(BaseModel):
    tenant_id: str
    enabled: bool
