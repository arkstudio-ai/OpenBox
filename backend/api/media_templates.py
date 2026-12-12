"""The shared app catalogue, owner-scoped trials and the administrator's review queue."""
from pathlib import Path
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from api.light import _raise, _scope
from auth.middleware import get_current_user
from auth.workspace import get_workspace
from light import media_templates as library, motion_assembly_admin, motion_clip_review, taxonomy
from light.mode import LightError
from light.motion_recommend import MotionFilters
from light.production_form import EntryId
from notifications.testing import live_admin

BASE = "/api/media-templates"
router = APIRouter(tags=["media-templates"])
author = APIRouter(prefix=BASE, dependencies=[Depends(get_workspace)])
admin = APIRouter(prefix=BASE + "/admin", dependencies=[Depends(live_admin)])


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str = Field(min_length=1, max_length=64)
    output_asset_id: str = Field(min_length=1, max_length=64)


IndustryId = Annotated[str, Field(min_length=1, max_length=32, pattern=taxonomy.ID)]
#: The industries a template is filed under; none, or all of them, is the universal template.
Industries = Annotated[list[IndustryId], Field(default_factory=list, max_length=taxonomy.MAX_INDUSTRIES)]


Scenes = Annotated[list[Annotated[str, Field(min_length=1, max_length=32)]] | None, Field(max_length=taxonomy.MAX_SCENES)]


class CatalogQuery(MotionFilters):
    model_config = ConfigDict(extra="ignore")

    entry_id: EntryId
    scene: str | None = Field(default=None, max_length=32)
    industry: IndustryId | None = None
    mode: Literal["motion"] | None = None

    def motion_filters(self) -> MotionFilters | None:
        selected = self.model_dump(include=set(MotionFilters.model_fields), exclude_defaults=True)
        return MotionFilters(**selected) if self.mode == "motion" or selected else None


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session_id: str | None = Field(default=None, min_length=1, max_length=64)
    scene: str | None = Field(default=None, min_length=1, max_length=32)
    #: Every type it is filed under; older clients send the single ``scene``.
    scenes: Scenes = None
    industries: Industries
    share_finished_preview: Literal[True]


class Classification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scene: str | None = Field(default=None, min_length=1, max_length=32)
    scenes: Scenes = None
    industries: Industries


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    decision: Literal["listed", "rejected", "withdrawn"]
    reason: str = Field(default="", max_length=2000)
    admin_trial_session_id: str | None = Field(default=None, min_length=1, max_length=64)

    @model_validator(mode="after")
    def require_reason(self):
        if self.decision != "listed" and not self.reason:
            raise ValueError("请填写原因")
        return self


class ClipReviewDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    review_id: str = Field(min_length=1, max_length=80)
    decision: Literal["bad", "retry"]
    reason: str = Field(min_length=1, max_length=1000)


class AssemblyRetry(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=1000)
    failed_at: AwareDatetime


async def checked(operation):
    try:
        return await operation
    except LightError as exc:
        _raise(exc)


@router.get(BASE + "/sample/{key}/{kind}")
async def builtin_sample(key: str, kind: Literal["video", "cover"]):
    root = Path(__file__).resolve().parents[1]
    if key == "gallery_wishes" and kind == "cover":
        path = root / "assets/video_templates/gallery-wishes/frames/gallery-open.jpg"
    else:
        name = (library.BUILTIN_VIDEO.get(key) or ("", None))[1]
        if not name:
            raise HTTPException(404)
        filename = name + (".mp4" if kind == "video" else ".jpg")
        path = root / "assets/media-template-samples" / filename
        if not path.is_file():
            path = root.parent / "mobile/assets/light_production" / filename
    if not path.is_file():
        raise HTTPException(404)
    return FileResponse(path, headers={"Cache-Control": "public, max-age=86400"})


@author.get("/categories")
async def categories(user=Depends(get_current_user)):
    _scope(user)
    known = await taxonomy.refresh()
    return {"entries": [entry.model_dump() for entry in known.entries],
            "industries": [{"id": industry.id, "label": industry.label} for industry in known.industries]}


@author.get("")
async def catalog(query: Annotated[CatalogQuery, Query()],
                  user=Depends(get_current_user)):
    _scope(user)
    return {"items": await library.catalog(query.entry_id, query.scene, query.industry, motion_filters=query.motion_filters())}


@author.get("/mine")
async def mine(user=Depends(get_current_user)):
    return {"items": await library.mine(*_scope(user))}


@author.get("/catalog/{edition_id}")
async def catalog_detail(edition_id: str, entry_id: EntryId, user=Depends(get_current_user)):
    _scope(user)
    return await checked(library.public_detail(entry_id, edition_id))


@author.post("/{edition_id}/trial", status_code=201)
async def start_trial(edition_id: str, user=Depends(get_current_user)):
    return await checked(library.start_trial(*_scope(user), edition_id, user.get("ui_language")))


@author.post("/{edition_id}/confirm")
async def confirm(edition_id: str, body: Confirmation, user=Depends(get_current_user)):
    return await checked(library.confirm(*_scope(user), edition_id, body.session_id, body.output_asset_id))


@author.post("/{edition_id}/submit")
async def submit(edition_id: str, body: Submission, user=Depends(get_current_user)):
    return await checked(library.submit(*_scope(user), edition_id, body.session_id, body.scene, body.industries, body.scenes))


@author.post("/{edition_id}/reopen", status_code=201)
async def reopen(edition_id: str, user=Depends(get_current_user)):
    return await checked(library.reopen(*_scope(user), edition_id))


@author.delete("/{edition_id}", status_code=204)
async def delete(edition_id: str, user=Depends(get_current_user)):
    await checked(library.delete_edition(edition_id, owner=_scope(user)))


@admin.get("")
async def queue(entry_id: EntryId | None = None, scene: str | None = Query(None, max_length=32),
                industry: str | None = Query(None, max_length=32, pattern=taxonomy.ID),
                status: Literal["pending", "listed", "rejected", "superseded", "withdrawn"] | None = None,
                q: str = Query("", max_length=80), limit: int = Query(30, ge=1, le=50),
                offset: int = Query(0, ge=0, le=10000)):
    return await library.admin_list(entry_id, scene, status, q.strip(), limit, offset, industry)


@admin.get("/motion/clip-reviews")
async def clip_reviews(status: Literal["pending", "retry_requested", "bad"] = "pending",
                       limit: int = Query(30, ge=1, le=50), offset: int = Query(0, ge=0, le=10000)):
    return await motion_clip_review.list_reviews(status, limit, offset)


@admin.get("/motion/clip-reviews/{job_id}/preview")
async def clip_review_preview(job_id: str):
    url = await checked(motion_clip_review.preview(job_id))
    return JSONResponse({"media_url": url}, headers={"Cache-Control": "no-store"})


@admin.post("/motion/clip-reviews/{job_id}/decision")
async def decide_clip_review(job_id: str, body: ClipReviewDecision, request: Request, user=Depends(live_admin)):
    return await checked(motion_clip_review.decide(
        job_id, body.review_id, body.decision, body.reason, user["user_id"],
        ip_address=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:512] or None,
    ))


@admin.get("/motion/assembly-retries")
async def assembly_retries(limit: int = Query(50, ge=1, le=50), offset: int = Query(0, ge=0, le=10000)):
    return await motion_assembly_admin.list_retries(limit, offset)


@admin.post("/motion/assembly-retries/{job_id}/retry")
async def retry_assembly(job_id: str, body: AssemblyRetry, request: Request, user=Depends(live_admin)):
    return await checked(motion_assembly_admin.retry(
        job_id, body.failed_at, body.reason, user["user_id"],
        ip_address=request.client.host if request.client else None,
        user_agent=(request.headers.get("user-agent") or "")[:512] or None,
    ))


@admin.get("/{edition_id}", dependencies=[Depends(get_workspace)])
async def detail(edition_id: str, user=Depends(live_admin)):
    if edition_id.startswith(library.video_templates.PREFIX):
        return await checked(library.legacy_detail(edition_id))
    return await checked(library.review_detail(edition_id, *_scope(user)))


@admin.delete("/{edition_id}", status_code=204)
async def delete_as_admin(edition_id: str):
    await checked(library.delete_edition(edition_id))


@admin.post("/{edition_id}/trial", status_code=201, dependencies=[Depends(get_workspace)])
async def start_admin_trial(edition_id: str, user=Depends(live_admin)):
    return await checked(library.start_admin_trial(*_scope(user), edition_id, user.get("ui_language")))


@admin.post("/{edition_id}/confirm", dependencies=[Depends(get_workspace)])
async def confirm_admin_trial(edition_id: str, body: Confirmation, user=Depends(live_admin)):
    return await checked(library.confirm_admin_trial(*_scope(user), edition_id, body.session_id, body.output_asset_id))


@admin.put("/{edition_id}/classification")
async def classify(edition_id: str, body: Classification):
    return await checked(library.classify(edition_id, body.scene, body.industries, body.scenes))


@admin.post("/{edition_id}/decision", dependencies=[Depends(get_workspace)])
async def decision(edition_id: str, body: Decision, request: Request, user=Depends(live_admin)):
    if edition_id.startswith(library.video_templates.PREFIX):
        from api.admin_skills import _settle
        from skill import user_library
        saved = await checked(library.legacy_detail(edition_id))
        if body.decision == "listed":
            _raise(library.conflict("历史待审模板需要创建新版本并完成精简版试做。"))
        expected = "listed" if body.decision == "withdrawn" else "pending"
        if saved["status"] != expected:
            _raise(library.conflict("模板审核状态已变化，请刷新。"))
        listing = user_library.LISTING_DELISTED if body.decision == "withdrawn" else body.decision
        result = await user_library.set_listing(saved["catalog_id"], listing, note=body.reason or None,
                                                actor_user_id=user["user_id"])
        return await _settle(result, action="admin.media_template.legacy_decision", admin=user,
                             request=request, detail={"note": body.reason})
    return await checked(library.decide(edition_id, *_scope(user), body.decision, body.reason,
                                        body.admin_trial_session_id))


router.include_router(author)
router.include_router(admin)
