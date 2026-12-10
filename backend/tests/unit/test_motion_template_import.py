"""Exercise the platform seed with a disposable database and object store."""

import json
from pathlib import Path

import pytest
from sqlalchemy import func, select

from core import oss
from db import base
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplate, MediaTemplateEdition
from db.models.session import Session
from db.models.user import User
from db.models.workspace import WorkspaceMember
from light import media_templates
from scripts import import_motion_template as importer

SEED = Path(__file__).resolve().parents[2] / "scripts/motion_template_seeds/selfie_chase.json"
WHITEBOX_PROMPT = "This private conversion prompt belongs to the archive."


class FixtureOSS:
    def __init__(self):
        self.data = {}
        self.fail_at = None

    async def head_object_info(self, key):
        return {"size": len(self.data[key])} if key in self.data else None

    async def put_object(self, key, data, *, content_type, forbid_overwrite):
        assert key not in self.data
        assert forbid_overwrite and content_type == "video/mp4"
        if len(self.data) == self.fail_at:
            raise RuntimeError("test storage unavailable")
        self.data[key] = data

    def presign_get(self, key, *_args):
        return f"https://fixtures.invalid/{key}"

    def _presign(self, _method, key, *_args, **_kwargs):
        return self.presign_get(key)


@pytest.fixture
async def import_db():
    previous = base._engine, base._session_factory
    engine = base.init_engine("sqlite+aiosqlite:///:memory:")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(base.Base.metadata.create_all)
        yield
    finally:
        await base.close_engine()
        base._engine, base._session_factory = previous


def probe_fixture(_path):
    return {
        "format": {"format_name": "mov,mp4", "duration": "15.0"},
        "streams": [{"codec_type": "video", "width": 854, "height": 480}],
    }


@pytest.fixture
def seed(tmp_path, monkeypatch):
    manifest = importer.Manifest.model_validate_json(SEED.read_bytes())
    raw = manifest.motion_spec
    raw["source"]["whitebox_prompt"] = WHITEBOX_PROMPT
    paths = [raw["segments"][0]["whitebox_key"], raw["source"]["original_key"],
             *(sample["output_key"] for sample in raw["samples"])]
    for ref in paths:
        path = tmp_path / ref
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(ref.encode("utf-8"))
    monkeypatch.setattr(importer, "_probe", probe_fixture)
    return manifest, tmp_path


def test_seed_validates_and_keeps_provenance_separate(seed):
    motion, assets = importer._bind_media(*seed)
    assert {item.key for item in motion.skeleton} == {
        "right_hand", "carried", "pursuers", "pursuer_prop", "street_gate", "speech", "ending",
    }
    assert next(item for item in motion.skeleton if item.key == "speech").max_chars == 55
    assert motion.segments[0].speech[0].chars == 55
    assert len(assets) == 5 and any("/source/" in asset.key for asset in assets)
    assert "/samples/" in motion.samples[0].output_key
    assert all(asset.key.startswith(importer.MOTION_OSS_PREFIX) for asset in assets)


def test_whitebox_with_audio_is_rejected(seed, monkeypatch):
    def probe(path):
        metadata = probe_fixture(path)
        if path.name.startswith("whitebox"):
            metadata["streams"].append({"codec_type": "audio"})
        return metadata

    monkeypatch.setattr(importer, "_probe", probe)
    with pytest.raises(ValueError, match="no audio track"):
        importer._bind_media(*seed)


def test_whitebox_cannot_run_into_an_extra_billable_second(seed, monkeypatch):
    manifest, root = seed
    manifest.motion_spec["segments"][0]["duration_sec"] = 10

    def probe(path):
        metadata = probe_fixture(path)
        if path.name.startswith("whitebox"):
            metadata["format"]["duration"] = "10.02"
        return metadata

    monkeypatch.setattr(importer, "_probe", probe)
    with pytest.raises(ValueError, match="whitebox duration must match"):
        importer._bind_media(manifest, root)


def test_archived_original_cannot_be_used_as_sample(seed):
    manifest, _ = seed
    manifest.motion_spec["samples"][0]["output_key"] = manifest.motion_spec["source"]["original_key"]
    with pytest.raises(ValueError, match="Preview samples must differ"):
        importer._bind_media(*seed)


@pytest.mark.parametrize("private_text", [WHITEBOX_PROMPT, "assets/source-15s-mute.mp4"])
def test_import_rejects_private_text_in_public_title(seed, private_text):
    manifest, root = seed
    manifest = manifest.model_copy(update={"title": private_text})
    with pytest.raises(ValueError, match="Merchant-facing text must not contain"):
        importer._bind_media(manifest, root)


async def test_repeat_import_preserves_edition_and_public_projection(import_db, seed, monkeypatch):
    manifest, _ = seed
    motion, assets = importer._bind_media(*seed)
    store = FixtureOSS()
    monkeypatch.setattr(oss, "get_oss", lambda: store)
    async with base.get_db_session() as db:
        edition, created = await importer.import_template(db, store, manifest, motion, assets)
        assert created and edition.status == "listed"
        edition_id = edition.id
    async with base.get_db_session() as db:
        repeated, created = await importer.import_template(db, store, manifest, motion, assets)
        assert not created and repeated.id == edition_id
        assert await db.scalar(select(func.count()).select_from(MediaTemplateEdition)) == 1
        assert len(store.data) == len(assets)

        listed, family = await media_templates.public_edition(db, "video", edition_id)
        owner = await db.get(User, family.owner_id)
        source_session = await db.get(Session, listed.source_session_id)
        source_asset = await db.get(FileAsset, listed.source_asset_id)
        assert owner.id == importer.MOTION_OWNER_ID and not owner.is_active
        assert not owner.password_hash and not owner.email and not owner.default_workspace_id
        assert family.workspace_id == importer.MOTION_WORKSPACE_ID
        assert await db.scalar(select(func.count()).select_from(WorkspaceMember)) == 0
        assert source_session.visibility == "private" and source_asset.transient
        assert source_asset.oss_key == motion.samples[0].output_key

        card = media_templates.item(listed, family)
        assert motion.samples[0].output_key in card["media_url"]
        pinned = await media_templates.pin(db, listed, "video")
        for merchant_value in (card, pinned):
            serialized = json.dumps(merchant_value)
            assert motion.source.original_key not in serialized
            assert WHITEBOX_PROMPT not in serialized
            assert motion.segments[0].whitebox_key not in serialized

    changed = manifest.model_copy(update={"title": "Different title"})
    async with base.get_db_session() as db:
        with pytest.raises(ValueError, match="slug already identifies a different edition"):
            await importer.import_template(db, store, changed, motion, assets)


async def test_partial_object_upload_can_retry(import_db, seed):
    manifest, _ = seed
    motion, assets = importer._bind_media(*seed)
    store = FixtureOSS()
    store.fail_at = 1
    with pytest.raises(RuntimeError, match="test storage unavailable"):
        async with base.get_db_session() as db:
            await importer.import_template(db, store, manifest, motion, assets)
    assert len(store.data) == 1
    async with base.get_db_session() as db:
        assert await db.get(MediaTemplate, "mf_motion_selfie-chase") is None
        assert await db.get(MediaTemplateEdition, "mt_motion_selfie-chase") is None

    store.fail_at = None
    async with base.get_db_session() as db:
        edition, created = await importer.import_template(db, store, manifest, motion, assets)
        assert created and edition.status == "listed"
        assert len(store.data) == len(assets)
