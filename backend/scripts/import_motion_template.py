"""Import one reviewed motion template into the platform media library.

Run from backend with python -m scripts.import_motion_template. The manifest
uses local MP4 paths relative to --media-root in place of OSS keys. Validation
uses ffprobe. Pass --apply to write to the configured database and OSS bucket.
Use the next explicit --version to publish a changed edition of the same slug.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from subprocess import DEVNULL, CalledProcessError, TimeoutExpired, check_output
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select, text, update

from core.config import get_config
from core.oss import get_oss
from db.base import close_engine, get_db_session, init_engine
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplate, MediaTemplateEdition
from db.models.project import Project
from db.models.session import Session
from db.models.user import User
from db.models.workspace import Workspace, WorkspaceMember
from light import motion_admissions, taxonomy
from light.media_motion_spec import MOTION_OSS_PREFIX, MOTION_OWNER_ID, MOTION_WORKSPACE_ID, MotionSpec
from light.mode import LightError
from light.video_templates import _portable

MIME = "video/mp4"
MAX_WHITEBOX_BYTES = 50 * 1024 * 1024
MAX_VERSION = 2**31 - 1
PLATFORM_PROJECT_ID = "platform_motion_templates_project"


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    slug: str = Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=48)
    title: str = Field(min_length=2, max_length=120)
    scene: str = Field(pattern=taxonomy.ID, max_length=32)
    tags: list[Annotated[str, Field(min_length=1, max_length=32)]] | None = Field(default=None, max_length=32)
    motion_spec: dict
    _clean_title = field_validator("title")(_portable)


@dataclass(frozen=True)
class MediaFile:
    path: Path
    key: str
    size: int
    digest: str


def _probe(path: Path) -> dict:
    try:
        output = check_output([
            "ffprobe", "-v", "error", "-show_entries",
            "format=duration,format_name:stream=codec_type,width,height:stream_side_data=rotation",
            "-of", "json", str(path),
        ], timeout=20, stderr=DEVNULL)
    except FileNotFoundError as exc:
        raise ValueError("ffprobe is required to validate local MP4s") from exc
    except (CalledProcessError, TimeoutExpired) as exc:
        raise ValueError(f"Cannot inspect {path.name}") from exc
    return json.loads(output)


def _inspect(path: Path, *, whitebox: bool) -> tuple[float, int, int]:
    probe = _probe(path)
    formats = probe.get("format", {}).get("format_name", "").split(",")
    videos = [stream for stream in probe.get("streams", []) if stream["codec_type"] == "video"]
    if "mp4" not in formats or len(videos) != 1:
        raise ValueError(f"{path.name} must be an MP4 with one video track")
    if whitebox and any(stream["codec_type"] == "audio" for stream in probe["streams"]):
        raise ValueError("The whitebox must have no audio track")
    stream = videos[0]
    width, height = stream["width"], stream["height"]
    if any(abs(row.get("rotation", 0)) % 180 == 90 for row in stream.get("side_data_list", [])):
        width, height = height, width
    return float(probe["format"]["duration"]), width, height


def _bind_media(manifest: Manifest, media_root: Path) -> tuple[MotionSpec, list[MediaFile]]:
    """Resolve each local file into an immutable, role-specific platform key."""
    root = media_root.resolve()
    media: dict[str, MediaFile] = {}

    def bind(record: dict, field: str, role: str) -> dict:
        ref = record.get(field)
        if not isinstance(ref, str) or Path(ref).is_absolute():
            raise ValueError(f"{field} must be a local MP4 path relative to --media-root")
        path = (root / ref).resolve()
        if not path.is_relative_to(root) or path.suffix.lower() != ".mp4" or not path.is_file():
            raise ValueError(f"{field} does not point to an MP4 beneath --media-root")
        size = path.stat().st_size
        if not size or (role == "whitebox" and size > MAX_WHITEBOX_BYTES):
            raise ValueError(f"Invalid {role} MP4 size: {path.name}")
        duration, width, height = _inspect(path, whitebox=role == "whitebox")
        if role == "whitebox":
            expected_duration = record.get("duration_sec")
            if not isinstance(expected_duration, (int, float)) or not 0 < duration <= 15 or (
                not expected_duration - 0.05 <= duration <= expected_duration
            ):
                raise ValueError("The whitebox duration must match segments[0].duration_sec and be at most 15 seconds")
            ratio = record.get("aspect_ratio")
            if not isinstance(ratio, str):
                raise ValueError("The whitebox must declare its aspect ratio")
            try:
                horizontal, vertical = map(int, ratio.split(":"))
            except ValueError:
                raise ValueError("The whitebox must declare its aspect ratio as width:height") from None
            # Encoders round frame sizes to even pixels, e.g. 854×480 for 16:9.
            if min(horizontal, vertical, width, height) <= 0 or abs(width * vertical - height * horizontal) > 2 * max(
                horizontal, vertical
            ):
                raise ValueError("The whitebox aspect ratio must match segments[0].aspect_ratio")
        with path.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        key = f"{MOTION_OSS_PREFIX}{manifest.slug}/{role}/{digest}.mp4"
        media[key] = MediaFile(path, key, size, digest)
        return {**record, field: key}

    raw = manifest.motion_spec
    segments = raw.get("segments")
    if not isinstance(segments, list) or len(segments) != 1 or not isinstance(segments[0], dict):
        raise ValueError("motion_spec must contain exactly one whitebox segment")
    samples = raw.get("samples")
    if not isinstance(samples, list) or not samples or any(not isinstance(sample, dict) for sample in samples):
        raise ValueError("motion_spec must contain at least one sample")
    source = raw.get("source")
    original_ref = None
    if isinstance(source, dict) and source.get("original_key") is not None:
        original_ref = source["original_key"]
        source = bind(source, "original_key", "source")
    motion = MotionSpec.model_validate({
        **raw,
        "segments": [bind(segments[0], "whitebox_key", "whitebox")],
        "samples": [bind(sample, "output_key", "samples") for sample in samples],
        "source": source,
    })
    if motion.use_original_soundtrack:
        from light.motion_soundtrack import SoundtrackError, validate_local_source

        try:
            validate_local_source(media[motion.source.original_key].path, motion.source.soundtrack_start_sec,
                                  motion.segments[0].duration_sec)
        except SoundtrackError as exc:
            raise ValueError(str(exc)) from None
    private_keys = [motion.segments[0].whitebox_key]
    if motion.source and motion.source.original_key:
        private_keys.append(motion.source.original_key)
    private_digests = {media[key].digest for key in private_keys}
    if any(media[sample.output_key].digest in private_digests for sample in motion.samples):
        raise ValueError("Preview samples must differ from the whitebox and archived original")
    merchant_data = json.dumps({"title": manifest.title, "tags": manifest.tags, "motion": motion.public_spec()},
                               ensure_ascii=False)
    private_data = (MOTION_OSS_PREFIX, original_ref, motion.source.whitebox_prompt if motion.source else None)
    if any(value and json.dumps(value, ensure_ascii=False)[1:-1] in merchant_data for value in private_data):
        raise ValueError("Merchant-facing text must not contain platform keys, the original path or conversion prompt")
    return motion, list(media.values())


async def _upload(oss, assets: list[MediaFile]) -> None:
    for asset in assets:
        existing = await oss.head_object_info(asset.key)
        if existing is not None:
            if existing["size"] != asset.size:
                raise ValueError(f"Size mismatch for existing platform object {asset.key}")
            continue
        data = await asyncio.to_thread(asset.path.read_bytes)
        if hashlib.sha256(data).hexdigest() != asset.digest:
            raise ValueError(f"{asset.path.name} changed after validation. Start a new import.")
        await oss.put_object(asset.key, data, content_type=MIME, forbid_overwrite=True)


async def _platform_project(db, stamp: datetime) -> None:
    """Reserve a private provenance scope without any merchant membership or login."""
    user = await db.get(User, MOTION_OWNER_ID)
    if user is None:
        db.add(User(id=MOTION_OWNER_ID, username=MOTION_OWNER_ID, is_active=False,
                    created_at=stamp, updated_at=stamp))
        await db.flush()
    elif (user.is_active or user.is_deleted or user.username != MOTION_OWNER_ID or user.role != "user"
          or any((user.email, user.phone_number, user.password_hash, user.oauth_provider, user.oauth_id,
                  user.default_workspace_id))):
        raise ValueError("Reserved platform template user is already in use")
    workspace = await db.get(Workspace, MOTION_WORKSPACE_ID)
    if workspace is None:
        db.add(Workspace(id=MOTION_WORKSPACE_ID, name="Platform motion templates", owner_user_id=MOTION_OWNER_ID,
                         created_at=stamp, updated_at=stamp))
        await db.flush()
    elif workspace.owner_user_id != MOTION_OWNER_ID or workspace.is_deleted or await db.scalar(
        select(WorkspaceMember.user_id).where(WorkspaceMember.workspace_id == MOTION_WORKSPACE_ID).limit(1)
    ):
        raise ValueError("Reserved platform template workspace is already in use")
    project = await db.get(Project, PLATFORM_PROJECT_ID)
    if project is None:
        db.add(Project(id=PLATFORM_PROJECT_ID, user_id=MOTION_OWNER_ID, workspace_id=MOTION_WORKSPACE_ID,
                       name="Platform motion templates", created_at=stamp, updated_at=stamp))
        await db.flush()
    elif (project.user_id, project.workspace_id) != (MOTION_OWNER_ID, MOTION_WORKSPACE_ID) or project.is_deleted:
        raise ValueError("Reserved platform template project is already in use")


async def _check_classification(db, scene: str, industries: list[str]) -> None:
    known = await taxonomy.for_write(db)
    if scene not in known.scene_ids("video"):
        raise ValueError(f"Unknown video scene: {scene}")
    for industry in industries:
        if known.industry(industry) is None:
            raise ValueError(f"Unknown motion template industry: {industry}")


async def import_template(db, oss, manifest: Manifest, motion: MotionSpec, assets: list[MediaFile], *,
                          version: int = 1) -> tuple[MediaTemplateEdition, bool]:
    """List an immutable edition. Retrying fills any missing platform objects."""
    motion_admissions.require_open()
    if not 1 <= version <= MAX_VERSION:
        raise ValueError(f"--version must be between 1 and {MAX_VERSION}")
    # Imports share a provenance scope. Serialize its creation and concurrent
    # retries, even when the family and the edition do not exist yet.
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": 0x4D4F54494F4E})

    family_id = f"mf_motion_{manifest.slug}"
    identity = manifest.slug
    if version > 1:
        # Leave room for every provenance ID to fit its 64-character column.
        digest = hashlib.sha256(f"{manifest.slug}:{version}".encode()).hexdigest()[:16]
        identity = f"{manifest.slug[:22]}_v{version}_{digest}"
    edition_id = f"mt_motion_{identity}"
    session_id = f"ses_motion_{identity}"
    asset_id = f"asset_motion_{identity}"
    preview_key = motion.samples[0].output_key
    industries = [] if motion.scope == "general" else [motion.scope]
    content = {
        "title": manifest.title, "scene": manifest.scene, "industries": industries,
        "recipe": motion.core, "motion_spec": motion.model_dump(mode="json"), "tags": manifest.tags,
        "video_spec": motion.video_spec(), "preview_key": preview_key, "preview_mime": MIME,
    }

    family = await db.get(MediaTemplate, family_id, with_for_update=True)
    if family and (family.entry_id, family.owner_id, family.workspace_id) != (
        "video", MOTION_OWNER_ID, MOTION_WORKSPACE_ID
    ):
        raise ValueError("This import slug already identifies a different template family")
    existing = await db.get(MediaTemplateEdition, edition_id)
    if existing is not None:
        if (family is None or (existing.template_id, existing.version, existing.source_session_id,
                               existing.source_asset_id) != (family_id, version, session_id, asset_id)
                or any(getattr(existing, name) != value for name, value in content.items())):
            raise ValueError("This import slug and version already identify a different edition. Use the next --version.")
    elif family:
        latest = await db.scalar(select(MediaTemplateEdition).where(MediaTemplateEdition.template_id == family_id)
                                 .order_by(MediaTemplateEdition.version.desc()).limit(1))
        if latest is None or latest.status not in {"listed", "withdrawn"}:
            raise ValueError("This platform template family has an unexpected latest edition state")
        if version != latest.version + 1:
            raise ValueError(f"Use --version {latest.version + 1} to publish the next edition")
        if all(getattr(latest, name) == value for name, value in content.items()):
            existing = latest
    elif version != 1:
        raise ValueError("Import this template slug with --version 1 first")

    if existing is None:
        if await db.get(Session, session_id) or await db.get(FileAsset, asset_id):
            raise ValueError("This import edition collides with existing provenance records")
        await _check_classification(db, manifest.scene, industries)

    stamp = datetime.now(timezone.utc)
    await _platform_project(db, stamp)
    await _upload(oss, assets)
    if existing is not None:
        return existing, False

    # A taxonomy edit during media upload must not leave a newly listed
    # version with an out-of-date scene.
    await taxonomy.lock_edit(db)
    await _check_classification(db, manifest.scene, industries)
    preview = next(asset for asset in assets if asset.key == preview_key)
    db.add(Session(id=session_id, user_id=MOTION_OWNER_ID, workspace_id=MOTION_WORKSPACE_ID,
                   project_id=PLATFORM_PROJECT_ID, title=manifest.title, visibility="private",
                   created_at=stamp, updated_at=stamp))
    if family is None:
        db.add(MediaTemplate(id=family_id, owner_id=MOTION_OWNER_ID, workspace_id=MOTION_WORKSPACE_ID, entry_id="video"))
    else:
        await db.execute(update(MediaTemplateEdition).where(MediaTemplateEdition.template_id == family_id,
                                                            MediaTemplateEdition.status == "listed")
                         .values(status="superseded"))
    db.add(FileAsset(id=asset_id, user_id=MOTION_OWNER_ID, workspace_id=MOTION_WORKSPACE_ID,
                     project_id=PLATFORM_PROJECT_ID, session_id=session_id, name=f"{manifest.title}.mp4",
                     oss_key=preview_key, mime=MIME, size=preview.size, status="ready", source="agent",
                     transient=True, created_at=stamp))
    await db.flush()
    edition = MediaTemplateEdition(id=edition_id, template_id=family_id, version=version, status="listed",
                                   source_session_id=session_id, source_asset_id=asset_id, created_at=stamp,
                                   submitted_at=stamp, **content)
    db.add(edition)
    await db.flush()
    return edition, True


async def _apply(manifest: Manifest, motion: MotionSpec, assets: list[MediaFile], version: int) -> dict:
    motion_admissions.require_open()
    init_engine(get_config().database_url)
    try:
        async with get_db_session() as db:
            edition, created = await import_template(db, get_oss(), manifest, motion, assets, version=version)
            return {"edition_id": edition.id, "version": edition.version, "status": edition.status, "created": created}
    finally:
        await close_engine()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--media-root", type=Path, help="Default: the manifest directory.")
    parser.add_argument("--version", type=int, default=1, help="Explicit next version of the same slug. Default: 1.")
    parser.add_argument("--apply", action="store_true", help="Write to the configured DB and OSS.")
    args = parser.parse_args()
    try:
        if not 1 <= args.version <= MAX_VERSION:
            raise ValueError(f"--version must be between 1 and {MAX_VERSION}")
        manifest = Manifest.model_validate_json(args.manifest.read_bytes())
        motion, assets = _bind_media(manifest, args.media_root or args.manifest.parent)
        if args.apply:
            result = asyncio.run(_apply(manifest, motion, assets, args.version))
        else:
            result = {"slug": manifest.slug, "version": args.version, "scene": manifest.scene,
                      "duration_sec": motion.segments[0].duration_sec, "samples": len(motion.samples), "validated": True}
    except (LightError, OSError, ValueError) as exc:
        parser.exit(2, f"{exc}\n")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
