"""Exercise the platform seed with a disposable database and object store."""

import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from api import admin, admin_billing
from core import oss
from db import base
from db.models.file_asset import FileAsset
from db.models.media_template import MediaTemplate, MediaTemplateEdition
from db.models.session import Session
from db.models.user import User
from db.models.workspace import Workspace, WorkspaceMember
from light import media_templates, motion_recommend
from light.mode import LightError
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
    assert len(motion.samples) == 3 and motion.samples[-1].preview_only
    assert any(asset.path.name == "G1-barber.mp4" for asset in assets)
    assert len(motion.public_spec()["samples"]) == 2
    assert "样片保留了白模中的长矛状物" not in json.dumps(motion.public_spec(), ensure_ascii=False)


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


async def test_pause_preserves_dry_run_and_refuses_import_before_database_or_oss(import_db, seed, monkeypatch):
    manifest, _ = seed
    store = FixtureOSS()
    monkeypatch.setenv("OPENBOX_MOTION_ADMISSIONS_PAUSED", "1")
    motion, assets = importer._bind_media(*seed)
    monkeypatch.setattr(importer, "init_engine", lambda *_: pytest.fail("paused CLI connected to the database"))
    with pytest.raises(LightError) as cli:
        await importer._apply(manifest, motion, assets, 1)
    assert cli.value.code == "MOTION_ADMISSIONS_PAUSED"
    async with base.get_db_session() as db:
        with pytest.raises(LightError) as direct:
            await importer.import_template(db, store, manifest, motion, assets)
        assert direct.value.code == "MOTION_ADMISSIONS_PAUSED"
        assert not store.data


def test_rollback_checks_session_snapshot_voice_capability_and_completed_history(seed):
    from scripts import check_motion_rollback as rollback

    motion, _ = importer._bind_media(*seed)
    pin = {"id": "m", "video_spec": motion.video_spec(), "motion_spec": motion.public_spec()}
    assert not list(rollback.check_pin(pin, {"m": motion}))
    assert list(rollback.check_pin(pin, {})) == ["pinned motion edition has no readable stored specification"]
    invalid = {**pin, "motion_spec": {**pin["motion_spec"], "segments": []}}
    assert list(rollback.check_pin(invalid, {"m": motion})) == ["saved motion pin cannot be decoded by this image"]

    asset = {"id": "asset_motion_voice_copy", "user_id": "u", "workspace_id": "w", "session_id": "s",
             "oss_key": "assets/u/asset_motion_voice_copy/ref.wav", "mime": "audio/wav", "size": 64,
             "transient": True, "recording": None}
    assert not list(rollback.check_voice_asset(asset, True))
    assert list(rollback.check_voice_asset(asset, False))
    assert list(rollback.check_voice_asset({**asset, "oss_key": "assets/other/ref.wav"}, True))
    recording = {**asset, "id": "merchant-upload", "mime": "audio/x-wav", "transient": False}
    recording["recording"] = {"asset": {key: recording[key] for key in
                                      ("id", "oss_key", "size", "mime", "workspace_id", "user_id")},
                             "etag": "object-etag", "sha256": "a" * 64, "facts": {"mime": "audio/wav"}}
    assert not list(rollback.check_voice_asset(recording, True))
    assert list(rollback.check_voice_asset({**recording, "workspace_id": "different"}, True))


@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
def test_rollback_ignores_historical_soundtrack_flags(status):
    from scripts import check_motion_rollback as rollback

    row = {"status": status, "batch_uses_original_soundtrack": True,
           "request_data": {"motion_batch": "batch", "motion_soundtrack": {"start_sec": 0}},
           "result_data": {"soundtrack_fallback": True, "soundtrack_processing": {"soundtrack_failures": 2}}}
    assert not list(rollback.check_job(row, {}, True, False))
    historical_batch = {"status": status, "request_data": {"motion_batch": "batch"},
                        "result_data": {"soundtrack_processing": {"asset_ids": ["a"], "delivery_failures": 2}}}
    assert not list(rollback.check_job(historical_batch, {}, True, False))


def test_rollback_requires_actual_live_soundtrack_state():
    from scripts import check_motion_rollback as rollback

    ordinary = {"status": "in_progress", "request_data": {"motion_batch": "batch"},
                "result_data": {"soundtrack_processing": {"asset_ids": ["a"], "delivery_failures": 2}}}
    assert not list(rollback.check_job(ordinary, {}, True, False))
    active = [
        {**ordinary, "batch_uses_original_soundtrack": True},
        {**ordinary, "request_data": {"motion_soundtrack": {"start_sec": 0}}},
        {**ordinary, "result_data": {"soundtrack_fallback": True}},
        {**ordinary, "result_data": {"soundtrack_processing": {"soundtrack_failures": 1}}},
    ]
    for row in active:
        assert list(rollback.check_job(row, {}, True, False)) == ["active soundtrack job requires soundtrack support"]
        assert not list(rollback.check_job(row, {}, True, True))
    bad_retry = {**ordinary, "result_data": {"soundtrack_processing": {"next_retry_at": "invalid"}}}
    assert list(rollback.check_job(bad_retry, {}, True, True)) == ["soundtrack job has invalid retry or lease dates"]


async def test_repeat_import_preserves_edition_and_public_projection(import_db, seed, monkeypatch):
    manifest, _ = seed
    motion, assets = importer._bind_media(*seed)
    store = FixtureOSS()
    monkeypatch.setattr(oss, "get_oss", lambda: store)
    async with base.get_db_session() as db:
        edition, created = await importer.import_template(db, store, manifest, motion, assets)
        assert created and edition.status == "listed"
        assert edition.industries == []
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
        assert card["industries"] == [] and card["scope"] == "general"
        assert motion.samples[0].output_key in card["media_url"]
        pinned = await media_templates.pin(db, listed, "video")
        for merchant_value in (card, pinned):
            serialized = json.dumps(merchant_value)
            assert motion.source.original_key not in serialized
            assert WHITEBOX_PROMPT not in serialized
            assert motion.segments[0].whitebox_key not in serialized

    changed = manifest.model_copy(update={"title": "Different title"})
    async with base.get_db_session() as db:
        with pytest.raises(ValueError, match="slug and version already identify a different edition"):
            await importer.import_template(db, store, changed, motion, assets)


async def test_industry_motion_template_uses_versioned_catalog_classification(import_db, seed, monkeypatch):
    manifest, _ = seed
    manifest.motion_spec["scope"] = "food"
    motion, assets = importer._bind_media(*seed)
    store = FixtureOSS()
    monkeypatch.setattr(oss, "get_oss", lambda: store)
    async with base.get_db_session() as db:
        edition, created = await importer.import_template(db, store, manifest, motion, assets)
        assert created and edition.industries == ["food"]
        edition_id = edition.id
    rows = await media_templates.catalog("video", manifest.scene, "food")
    card = next(row for row in rows if row["id"] == edition_id)
    assert card["industries"] == ["food"] and card["industry_labels"] == ["餐饮"]
    assert card["scope"] == "food" and card["mode"] == "motion"
    assert edition_id not in {row["id"] for row in await media_templates.catalog("video", manifest.scene, "beauty")}
    with pytest.raises(LightError, match="请发布新版本"):
        await media_templates.classify(edition_id, manifest.scene, ["beauty"])


async def test_motion_recommendation_filters_then_ranks_industry_and_topic(import_db, seed, monkeypatch):
    from store.service import create_store

    manifest, root = seed
    store = FixtureOSS()
    monkeypatch.setattr(oss, "get_oss", lambda: store)
    monkeypatch.setattr(motion_recommend.examples, "shop_context", AsyncMock(return_value={"industry": "food"}))

    experiments = [
        ("food-tagged", "food", ["Ｃｈａｓｅ"], "optional"),
        ("food-untagged", "food", [], "optional"),
        ("universal", "general", ["chase", "launch"], "optional"),
        ("universal-last", "general", [], "optional"),
        ("hard-mismatch", "food", ["chase", "launch"], "required"),
        ("unrelated", "beauty", ["chase", "launch"], "optional"),
    ]
    ids = {}
    async with base.get_db_session() as db:
        for slug, scope, tags, requirement in experiments:
            entry = manifest.model_copy(update={"slug": slug, "tags": tags})
            motion, media = importer._bind_media(entry, root)
            motion = motion.model_copy(update={"scope": scope, "needs": {"hero_image": requirement, "product_image": "optional"}})
            edition, _ = await importer.import_template(db, store, entry, motion, media)
            ids[slug] = edition.id

    criteria = motion_recommend.MotionFilters(hero_image="optional")
    ranked = await motion_recommend.recommend("merchant", criteria, topic_tags=["Chase", "launch"])
    assert [item["id"] for item in ranked] == [ids[key] for key in ("food-tagged", "food-untagged", "universal")]
    assert all("original_key" not in item and "whitebox_key" not in item for item in ranked)
    filtered = await motion_recommend.recommend("merchant", criteria, topic_tags=["launch"], exclude_ids=[ids["food-tagged"]])
    assert [item["id"] for item in filtered] == [ids[key] for key in ("food-untagged", "universal", "universal-last")]
    no_industry = await motion_recommend.recommend("merchant", criteria, industry="unknown", topic_tags=["chase"])
    assert [item["id"] for item in no_industry] == [ids["universal"], ids["universal-last"]]
    assert await motion_recommend.recommend("merchant", motion_recommend.MotionFilters(duration_sec=11)) == []
    stamp = datetime.now(timezone.utc)
    async with base.get_db_session() as db:
        db.add(User(id="merchant", username="Merchant", created_at=stamp, updated_at=stamp))
        await db.flush()
        db.add(Workspace(id="merchant-shop", name="Shop", owner_user_id="merchant",
                         created_at=stamp, updated_at=stamp))
    await create_store(workspace_id="merchant-shop", user_id="merchant", name="Salon", category="beauty")
    current_shop = await motion_recommend.recommend("merchant", criteria, workspace_id="merchant-shop",
                                                   topic_tags=["chase"])
    assert [item["id"] for item in current_shop] == [ids[key] for key in ("unrelated", "universal", "universal-last")]


async def test_explicit_next_version_replaces_listing_without_invalidating_pins(import_db, seed):
    manifest, root = seed
    motion, assets = importer._bind_media(*seed)
    store = FixtureOSS()
    async with base.get_db_session() as db:
        with pytest.raises(ValueError, match="--version 1 first"):
            await importer.import_template(db, store, manifest, motion, assets, version=2)
        initial, created = await importer.import_template(db, store, manifest, motion, assets)
        assert created and initial.version == 1
        original_pin = await media_templates.pin(db, initial, "video")
        original_family_id = initial.template_id
    changed = manifest.model_copy(update={"title": "新的追逐故事"})
    sample = root / manifest.motion_spec["samples"][0]["output_key"]
    sample.write_bytes(b"Updated sample content")
    new_motion, new_assets = importer._bind_media(changed, root)
    async with base.get_db_session() as db:
        with pytest.raises(ValueError, match="Use --version 2"):
            await importer.import_template(db, store, changed, new_motion, new_assets, version=3)
        revised, created = await importer.import_template(db, store, changed, new_motion, new_assets, version=2)
        assert created and revised.version == 2 and revised.template_id == original_family_id
        revised_id = revised.id
    async with base.get_db_session() as db:
        historical, created = await importer.import_template(db, store, manifest, motion, assets)
        assert not created and historical.status == "superseded"
        repeated, created = await importer.import_template(db, store, changed, new_motion, new_assets, version=2)
        assert not created and repeated.id == revised_id
        unchanged, created = await importer.import_template(db, store, changed, new_motion, new_assets, version=3)
        assert not created and unchanged.id == revised_id
        assert await db.scalar(select(func.count()).select_from(MediaTemplateEdition)) == 2
        with pytest.raises(LightError):
            await media_templates.public_edition(db, "video", historical.id)
        listed, _ = await media_templates.public_edition(db, "video", revised_id)
        assert listed.preview_key == new_motion.samples[0].output_key
        old_form = await media_templates.restore_pin(db, {"media_template": original_pin})
        assert old_form["media_template"] == original_pin
        assert historical.preview_key in store.data and listed.preview_key in store.data
        assert len(store.data) == len(assets) + 1


async def test_platform_provenance_leaves_account_and_subscription_counts_unchanged(import_db, seed, monkeypatch):
    manifest, _ = seed
    motion, assets = importer._bind_media(*seed)
    stamp = datetime.now(timezone.utc)
    async with base.get_db_session() as db:
        db.add(User(id="buyer", username="Buyer", is_active=False, created_at=stamp, updated_at=stamp))
        await db.flush()
        db.add(Workspace(id="buyer_ws", owner_user_id="buyer", name="Shop", created_at=stamp, updated_at=stamp))
        await importer.import_template(db, FixtureOSS(), manifest, motion, assets)
    monkeypatch.setattr(admin, "record", AsyncMock())
    monkeypatch.setattr(admin_billing, "record", AsyncMock())
    requester = {"user_id": "operator"}
    accounts = await admin.list_users(None, offset=0, limit=1, admin=requester)
    assert accounts["total"] == 1 and [user["id"] for user in accounts["items"]] == ["buyer"]
    filtered = await admin.list_users(None, q=importer.MOTION_OWNER_ID, offset=0, limit=1, admin=requester)
    assert filtered["total"] == 0
    subscriptions = await admin_billing.list_subscriptions(None, state="free", offset=0, limit=1, admin=requester)
    assert subscriptions["total"] == 1
    assert subscriptions["items"][0]["workspace"]["id"] == "buyer_ws"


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


def test_import_refuses_silent_original_window_even_if_an_audio_track_is_declared(seed, monkeypatch):
    from light import motion_soundtrack
    from types import SimpleNamespace

    manifest, root = seed
    spec = manifest.motion_spec
    spec["use_original_soundtrack"] = True
    spec["source"]["soundtrack_start_sec"] = 0
    spec["segments"][0]["speech"] = []
    for sample in spec["samples"]:
        sample["prompt"] = "No one speaks in this example."

    calls = []

    def decode(args, **options):
        calls.append(args[0])
        output = (b'{"streams":[{"codec_type":"video","duration":"15"},{"codec_type":"audio","duration":"15"}]}'
                  if args[0] == "ffprobe" else bytes(15 * 8000 * 2 * 2))
        return SimpleNamespace(stdout=output)

    monkeypatch.setattr(motion_soundtrack.subprocess, "run", decode)
    with pytest.raises(ValueError, match=motion_soundtrack.SOURCE_ERROR):
        importer._bind_media(manifest, root)
    assert calls == ["ffprobe", "ffmpeg"]
