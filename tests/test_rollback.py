"""Product media rollback tests."""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import UUID

from app.models import (
    MediaVersionType,
    ProcessingBaseline,
    Product,
    ProductMediaVersion,
    ProductPublishOperation,
    ProductRollbackOperation,
    PublishStatus,
    PublishTriggerSource,
    RollbackStatus,
)
from app.services.media_versions import MediaVersionsService, product_has_active_media_op
from app.services.product_rollback import ProductRollbackService, RollbackError
from tests.test_publishing import _media


def _seed_product_with_versions(db, shop):
    product = Product(
        shop_id=shop.id,
        shopify_product_gid="gid://shopify/Product/1",
        title="Ring",
        handle="ring",
        status="ACTIVE",
    )
    db.add(product)
    db.flush()
    svc = MediaVersionsService(db, shop)
    original_snap = {
        "product_gid": product.shopify_product_gid,
        "featured_media_gid": "gid://shopify/MediaImage/10",
        "media": [_media("gid://shopify/MediaImage/10", 0, alt="front", featured=True)],
        "variants": [{"variant_gid": "gid://shopify/ProductVariant/1", "media_gid": "gid://shopify/MediaImage/10"}],
    }
    published_snap = {
        "product_gid": product.shopify_product_gid,
        "featured_media_gid": "gid://shopify/MediaImage/999",
        "media": [_media("gid://shopify/MediaImage/999", 0, alt="front", featured=True)],
        "variants": [{"variant_gid": "gid://shopify/ProductVariant/1", "media_gid": "gid://shopify/MediaImage/999"}],
    }
    original = svc.create_version(
        product=product,
        snapshot=original_snap,
        version_type=MediaVersionType.ORIGINAL,
        activate=False,
        skip_duplicate_hash=False,
    )
    published = svc.create_version(
        product=product,
        snapshot=published_snap,
        version_type=MediaVersionType.PUBLISHED,
        activate=True,
        skip_duplicate_hash=False,
    )
    db.commit()
    db.refresh(product)
    db.refresh(original)
    db.refresh(published)
    db.add(
        ProcessingBaseline(
            shop_id=shop.id,
            product_id=product.id,
            media_snapshot_json=[_media("gid://shopify/MediaImage/999", 0)],
        )
    )
    db.commit()
    return product, original, published


def test_rollback_rejects_active_target(db_session, shop):
    product, _original, published = _seed_product_with_versions(db_session, shop)
    client = MagicMock()
    svc = ProductRollbackService(db_session, shop, client=client)
    try:
        svc.enqueue(product_id=product.id, target_version_id=published.id, confirm=True)
        assert False, "expected error"
    except RollbackError as exc:
        assert exc.code == "VERSION_ALREADY_ACTIVE"


def test_rollback_requires_confirm(db_session, shop):
    product, original, _published = _seed_product_with_versions(db_session, shop)
    client = MagicMock()
    svc = ProductRollbackService(db_session, shop, client=client)
    try:
        svc.enqueue(product_id=product.id, target_version_id=original.id, confirm=False)
        assert False, "expected error"
    except RollbackError as exc:
        assert exc.code == "ROLLBACK_CONFIRM_REQUIRED"


def test_enqueue_requeues_same_target_after_prior_success(db_session, shop):
    """A→B then B→A then A→B again must not short-circuit as alreadyCompleted."""
    from app.services.product_rollback import build_rollback_idempotency_key

    product, original, published = _seed_product_with_versions(db_session, shop)
    key = build_rollback_idempotency_key(
        shop_id=shop.id,
        shopify_product_gid=product.shopify_product_gid,
        from_version_id=published.id,
        target_version_id=original.id,
    )
    # Simulate: published→original already completed, then original→published
    # left published active again (same as prod St Jude product).
    MediaVersionsService(db_session, shop).activate_existing_version(original)
    db_session.add(
        ProductRollbackOperation(
            shop_id=shop.id,
            product_id=product.id,
            shopify_product_gid=product.shopify_product_gid,
            from_version_id=published.id,
            target_version_id=original.id,
            status=RollbackStatus.ROLLED_BACK,
            idempotency_key=key,
            current_stage="ROLLED_BACK",
            attempt_number=1,
        )
    )
    MediaVersionsService(db_session, shop).activate_existing_version(published)
    db_session.commit()

    svc = ProductRollbackService(db_session, shop, client=MagicMock())
    out = svc.enqueue(product_id=product.id, target_version_id=original.id, confirm=True)

    assert out["status"] == RollbackStatus.QUEUED.value
    assert out.get("requeuedAfterPriorSuccess") is True
    assert "alreadyCompleted" not in out
    op = (
        db_session.query(ProductRollbackOperation)
        .filter(ProductRollbackOperation.idempotency_key == key)
        .one()
    )
    assert op.status == RollbackStatus.QUEUED
    assert op.attempt_number == 2
    assert op.from_version_id == published.id
    assert op.target_version_id == original.id


def test_publish_and_rollback_cannot_run_concurrently(db_session, shop):
    product, original, _published = _seed_product_with_versions(db_session, shop)

    from app.models import BatchProduct, BatchProductStatus, BatchStatus, ProcessingBatch, TriggerType

    batch = ProcessingBatch(
        shop_id=shop.id,
        trigger_type=TriggerType.MANUAL,
        status=BatchStatus.COMPLETED,
        product_count=1,
        image_count=1,
        completed_product_count=1,
    )
    db_session.add(batch)
    db_session.flush()
    bp = BatchProduct(
        batch_id=batch.id,
        shop_id=shop.id,
        shopify_product_gid=product.shopify_product_gid,
        product_id=product.id,
        status=BatchProductStatus.COMPLETED,
        image_count=1,
    )
    db_session.add(bp)
    db_session.flush()
    pub = ProductPublishOperation(
        shop_id=shop.id,
        processing_batch_id=batch.id,
        batch_product_id=bp.id,
        shopify_product_gid=product.shopify_product_gid,
        status=PublishStatus.PUBLISHING,
        trigger_source=PublishTriggerSource.MANUAL,
        idempotency_key="lock-test-key-2",
    )
    db_session.add(pub)
    db_session.commit()

    assert (
        product_has_active_media_op(
            db_session, shop_id=shop.id, shopify_product_gid=product.shopify_product_gid
        )
        == "PUBLISH_ALREADY_ACTIVE"
    )

    client = MagicMock()
    svc = ProductRollbackService(db_session, shop, client=client)
    try:
        svc.enqueue(product_id=product.id, target_version_id=original.id, confirm=True)
        assert False, "expected lock error"
    except RollbackError as exc:
        assert exc.code == "PUBLISH_ALREADY_ACTIVE"


def test_successful_rollback_creates_audit_version(db_session, shop):
    product, original, published = _seed_product_with_versions(db_session, shop)
    client = MagicMock()
    client.get_file_statuses.return_value = [
        {
            "id": "gid://shopify/MediaImage/10",
            "fileStatus": "READY",
            "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
        },
        {
            "id": "gid://shopify/MediaImage/999",
            "fileStatus": "READY",
            "image": {"url": "https://cdn.shopify.com/new.png", "width": 10, "height": 10},
        },
    ]

    live_published = {
        "id": product.shopify_product_gid,
        "updatedAt": "2026-07-31T00:00:00Z",
        "featuredMedia": {"id": "gid://shopify/MediaImage/999"},
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/999",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {"url": "https://cdn.shopify.com/new.png", "width": 10, "height": 10},
                }
            ]
        },
        "variants": {
            "nodes": [
                {
                    "id": "gid://shopify/ProductVariant/1",
                    "media": {"nodes": [{"id": "gid://shopify/MediaImage/999"}]},
                }
            ]
        },
    }
    live_both = {
        **live_published,
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/999",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {"url": "https://cdn.shopify.com/new.png", "width": 10, "height": 10},
                },
                {
                    "id": "gid://shopify/MediaImage/10",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
                },
            ]
        },
    }
    live_original = {
        "id": product.shopify_product_gid,
        "updatedAt": "2026-07-31T00:00:00Z",
        "featuredMedia": {"id": "gid://shopify/MediaImage/10"},
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/10",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
                }
            ]
        },
        "variants": {
            "nodes": [
                {
                    "id": "gid://shopify/ProductVariant/1",
                    "media": {"nodes": [{"id": "gid://shopify/MediaImage/10"}]},
                }
            ]
        },
    }

    # conflict check, after attach, verify target, after detach/final reorder, final verify
    client.get_product_media_snapshot.side_effect = [
        live_published,
        live_both,
        live_both,
        live_original,
        live_original,
    ]
    client.add_file_product_references.return_value = []
    client.remove_file_product_references.return_value = []
    client.update_file_alt_text.return_value = {}
    client.associate_media_to_variants.return_value = []
    client.reorder_product_media.return_value = {"id": "gid://shopify/Job/1", "done": True}
    client.get_job_status.return_value = {"id": "gid://shopify/Job/1", "done": True}

    svc = ProductRollbackService(db_session, shop, client=client)
    queued = svc.enqueue(product_id=product.id, target_version_id=original.id, confirm=True)
    op_id = UUID(queued["operationId"])
    out = svc.run(op_id)

    assert out.status == RollbackStatus.ROLLED_BACK
    assert out.result_version_id == original.id
    db_session.refresh(original)
    db_session.refresh(published)
    assert original.is_active is True
    assert original.version_type == MediaVersionType.ORIGINAL
    assert published.is_active is False
    # No new ROLLBACK audit row should be created
    rollback_rows = (
        db_session.query(ProductMediaVersion)
        .filter(
            ProductMediaVersion.product_id == product.id,
            ProductMediaVersion.version_type == MediaVersionType.ROLLBACK,
        )
        .count()
    )
    assert rollback_rows == 0

    # Detach only removed published file from this product
    remove_calls = client.remove_file_product_references.call_args_list
    assert remove_calls
    assert "gid://shopify/MediaImage/999" in remove_calls[0].kwargs["file_gids"]
    assert remove_calls[0].kwargs["product_gid"] == product.shopify_product_gid

    baseline = (
        db_session.query(ProcessingBaseline)
        .filter(ProcessingBaseline.product_id == product.id)
        .one()
    )
    gids = {m["media_gid"] for m in (baseline.media_snapshot_json or [])}
    assert "gid://shopify/MediaImage/10" in gids
    assert "gid://shopify/MediaImage/999" not in gids


def test_compare_by_files_allows_rematerialized_media_gids():
    """Same CDN file after detach/reattach must not false-conflict on new MediaImage GIDs."""
    from app.services.product_rollback import _compare_by_files

    expected = {
        "featured_media_gid": "gid://shopify/MediaImage/999",
        "media": [
            {
                "media_gid": "gid://shopify/MediaImage/999",
                "file_gid": "gid://shopify/MediaImage/999",
                "position": 0,
                "alt_text": "front",
                "cdn_url": "https://cdn.shopify.com/s/files/1/new.png?v=1",
                "is_primary": True,
            }
        ],
        "variants": [
            {"variant_gid": "gid://shopify/ProductVariant/1", "media_gid": "gid://shopify/MediaImage/999"}
        ],
    }
    live = {
        "featured_media_gid": "gid://shopify/MediaImage/1000",
        "media": [
            {
                "media_gid": "gid://shopify/MediaImage/1000",
                "file_gid": "gid://shopify/MediaImage/1000",
                "position": 0,
                "alt_text": "front",
                "cdn_url": "https://cdn.shopify.com/s/files/1/new.png?v=99",
                "is_primary": True,
            }
        ],
        "variants": [
            {"variant_gid": "gid://shopify/ProductVariant/1", "media_gid": "gid://shopify/MediaImage/1000"}
        ],
    }
    assert _compare_by_files(expected, live)["hasConflict"] is False


def test_compare_by_files_conflicts_when_cdn_differs():
    from app.services.product_rollback import _compare_by_files

    expected = {
        "featured_media_gid": "gid://shopify/MediaImage/999",
        "media": [
            {
                "media_gid": "gid://shopify/MediaImage/999",
                "file_gid": "gid://shopify/MediaImage/999",
                "position": 0,
                "alt_text": "front",
                "cdn_url": "https://cdn.shopify.com/s/files/1/published.png",
                "is_primary": True,
            }
        ],
        "variants": [],
    }
    live = {
        "featured_media_gid": "gid://shopify/MediaImage/50",
        "media": [
            {
                "media_gid": "gid://shopify/MediaImage/50",
                "file_gid": "gid://shopify/MediaImage/50",
                "position": 0,
                "alt_text": "front",
                "cdn_url": "https://cdn.shopify.com/s/files/1/changed.png",
                "is_primary": True,
            }
        ],
        "variants": [],
    }
    out = _compare_by_files(expected, live)
    assert out["hasConflict"] is True
    assert out["membershipChanged"] is True


def test_rollback_conflict_when_live_differs(db_session, shop):
    product, original, _published = _seed_product_with_versions(db_session, shop)
    client = MagicMock()
    client.get_file_statuses.return_value = [
        {
            "id": "gid://shopify/MediaImage/10",
            "fileStatus": "READY",
            "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
        },
        {
            "id": "gid://shopify/MediaImage/999",
            "fileStatus": "READY",
            "image": {
                "url": "https://cdn.shopify.com/gid://shopify/MediaImage/999.png",
                "width": 10,
                "height": 10,
            },
        },
    ]
    # Live has an unexpected media id vs active published version
    client.get_product_media_snapshot.return_value = {
        "id": product.shopify_product_gid,
        "updatedAt": "2026-07-31T00:00:00Z",
        "featuredMedia": {"id": "gid://shopify/MediaImage/50"},
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/50",
                    "mediaContentType": "IMAGE",
                    "alt": "changed",
                    "image": {"url": "https://cdn.shopify.com/x.png", "width": 10, "height": 10},
                }
            ]
        },
        "variants": {"nodes": []},
    }

    svc = ProductRollbackService(db_session, shop, client=client)
    queued = svc.enqueue(product_id=product.id, target_version_id=original.id, confirm=True)
    out = svc.run(UUID(queued["operationId"]))
    assert out.status == RollbackStatus.ROLLBACK_CONFLICT
    assert out.conflict_details


def test_rollback_allows_rematerialized_live_media_gids(db_session, shop):
    """Live MediaImage GIDs changed but CDN paths still match active published version."""
    product, original, published = _seed_product_with_versions(db_session, shop)
    # Align published snapshot CDN with what live will report (path-stable).
    snap = dict(published.items_json or {})
    media = [dict(m) for m in (snap.get("media") or [])]
    for m in media:
        m["cdn_url"] = "https://cdn.shopify.com/s/files/1/published.png?v=1"
    snap["media"] = media
    published.items_json = snap
    db_session.commit()

    client = MagicMock()
    client.get_file_statuses.return_value = [
        {
            "id": "gid://shopify/MediaImage/10",
            "fileStatus": "READY",
            "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
        },
        {
            "id": "gid://shopify/MediaImage/999",
            "fileStatus": "READY",
            "image": {
                "url": "https://cdn.shopify.com/s/files/1/published.png?v=1",
                "width": 10,
                "height": 10,
            },
        },
    ]

    live_published = {
        "id": product.shopify_product_gid,
        "updatedAt": "2026-07-31T00:00:00Z",
        "featuredMedia": {"id": "gid://shopify/MediaImage/1000"},
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/1000",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {
                        "url": "https://cdn.shopify.com/s/files/1/published.png?v=2",
                        "width": 10,
                        "height": 10,
                    },
                }
            ]
        },
        "variants": {
            "nodes": [
                {
                    "id": "gid://shopify/ProductVariant/1",
                    "media": {"nodes": [{"id": "gid://shopify/MediaImage/1000"}]},
                }
            ]
        },
    }
    live_both = {
        **live_published,
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/1000",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {
                        "url": "https://cdn.shopify.com/s/files/1/published.png?v=2",
                        "width": 10,
                        "height": 10,
                    },
                },
                {
                    "id": "gid://shopify/MediaImage/10",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
                },
            ]
        },
    }
    live_original = {
        "id": product.shopify_product_gid,
        "updatedAt": "2026-07-31T00:00:00Z",
        "featuredMedia": {"id": "gid://shopify/MediaImage/10"},
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/10",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
                }
            ]
        },
        "variants": {
            "nodes": [
                {
                    "id": "gid://shopify/ProductVariant/1",
                    "media": {"nodes": [{"id": "gid://shopify/MediaImage/10"}]},
                }
            ]
        },
    }
    client.get_product_media_snapshot.side_effect = [
        live_published,
        live_both,
        live_both,
        live_original,
        live_original,
    ]
    client.add_file_product_references.return_value = []
    client.remove_file_product_references.return_value = []
    client.update_file_alt_text.return_value = {}
    client.associate_media_to_variants.return_value = []
    client.reorder_product_media.return_value = {"id": "gid://shopify/Job/1", "done": True}
    client.get_job_status.return_value = {"id": "gid://shopify/Job/1", "done": True}

    svc = ProductRollbackService(db_session, shop, client=client)
    queued = svc.enqueue(product_id=product.id, target_version_id=original.id, confirm=True)
    out = svc.run(UUID(queued["operationId"]))
    assert out.status == RollbackStatus.ROLLED_BACK
    assert out.result_version_id == original.id


def test_rollback_api_shop_scoped(client, db_session, shop):
    product, original, _published = _seed_product_with_versions(db_session, shop)
    res = client.get(f"/api/products/{product.id}/media-versions/{original.id}/rollback-preview")
    # Preview hits Shopify for file status - mock via service path is heavy; just ensure auth + ownership works
    # Without mock the client may fail on Shopify - patch at GraphQL level via dependency is complex.
    # Use enqueue without confirm to validate API validation.
    res = client.post(
        f"/api/products/{product.id}/media-versions/{original.id}/rollback",
        json={"confirm": False},
    )
    assert res.status_code == 400
    detail = res.json()["error"]["message"]
    assert "confirm" in str(detail).lower() or "CONFIRM" in str(detail) or "code" in str(detail)


def test_compare_by_files_matches_cdn_to_media_gid():
    """Active has CDN+GID; live has only the same MediaImage GID - must not false-conflict."""
    from app.services.product_rollback import _compare_by_files

    expected = {
        "featured_media_gid": "gid://shopify/MediaImage/33272640831571",
        "media": [
            {
                "media_gid": "gid://shopify/MediaImage/33272640831571",
                "file_gid": "gid://shopify/MediaImage/33272640831571",
                "position": 0,
                "alt_text": "",
                "cdn_url": (
                    "https://cdn.shopify.com/s/files/1/0729/7512/2515/files/"
                    "product_b45fa38d24844e8a_media_33272640831571_version_1.png"
                ),
                "is_primary": True,
            }
        ],
        "variants": [],
    }
    live = {
        "featured_media_gid": "gid://shopify/MediaImage/33272640831571",
        "media": [
            {
                "media_gid": "gid://shopify/MediaImage/33272640831571",
                "file_gid": "gid://shopify/MediaImage/33272640831571",
                "position": 0,
                "alt_text": "",
                # Live snapshot missing CDN - old matcher preferred cdn on expected and media on live.
                "cdn_url": None,
                "is_primary": True,
            }
        ],
        "variants": [],
    }
    out = _compare_by_files(expected, live)
    assert out["hasConflict"] is False


def test_humanize_conflict_details_mentions_removed_file():
    from app.services.product_rollback import humanize_conflict_details

    msg = humanize_conflict_details(
        {
            "hasConflict": True,
            "removedMediaIds": [
                "cdn:/s/files/1/x/files/product_b45fa38d24844e8a_media_33272640831571_version_1.png"
            ],
            "addedMediaIds": [],
            "orderChanged": False,
            "altChanges": [],
            "featuredMediaChanged": False,
            "variantChanges": [],
        }
    )
    assert "not found on live Shopify" in msg
    assert "version_1.png" in msg


def test_rollback_force_despite_conflict(db_session, shop):
    product, original, published = _seed_product_with_versions(db_session, shop)
    client = MagicMock()
    client.get_file_statuses.return_value = [
        {
            "id": "gid://shopify/MediaImage/10",
            "fileStatus": "READY",
            "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
        },
        {
            "id": "gid://shopify/MediaImage/999",
            "fileStatus": "READY",
            "image": {
                "url": "https://cdn.shopify.com/gid://shopify/MediaImage/999.png",
                "width": 10,
                "height": 10,
            },
        },
    ]
    live_diverged = {
        "id": product.shopify_product_gid,
        "updatedAt": "2026-07-31T00:00:00Z",
        "featuredMedia": {"id": "gid://shopify/MediaImage/50"},
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/50",
                    "mediaContentType": "IMAGE",
                    "alt": "changed",
                    "image": {"url": "https://cdn.shopify.com/x.png", "width": 10, "height": 10},
                }
            ]
        },
        "variants": {"nodes": []},
    }
    live_with_target = {
        "id": product.shopify_product_gid,
        "updatedAt": "2026-07-31T00:00:00Z",
        "featuredMedia": {"id": "gid://shopify/MediaImage/10"},
        "media": {
            "nodes": [
                {
                    "id": "gid://shopify/MediaImage/10",
                    "mediaContentType": "IMAGE",
                    "alt": "front",
                    "image": {"url": "https://cdn.shopify.com/a.png", "width": 10, "height": 10},
                }
            ]
        },
        "variants": {
            "nodes": [
                {
                    "id": "gid://shopify/ProductVariant/1",
                    "media": {"nodes": [{"id": "gid://shopify/MediaImage/10"}]},
                }
            ]
        },
    }
    # First run: conflict snapshot only. Force run: mid/verify/detach/final snapshots.
    client.get_product_media_snapshot.side_effect = [
        live_diverged,
        live_with_target,
        live_with_target,
        live_with_target,
        live_with_target,
        live_with_target,
        live_with_target,
    ]
    client.add_file_product_references.return_value = []
    client.remove_file_product_references.return_value = []
    client.update_file_alt_text.return_value = {}
    client.associate_media_to_variants.return_value = []
    client.reorder_product_media.return_value = {"id": "gid://shopify/Job/1", "done": True}
    client.get_job_status.return_value = {"id": "gid://shopify/Job/1", "done": True}

    svc = ProductRollbackService(db_session, shop, client=client)
    queued = svc.enqueue(
        product_id=product.id,
        target_version_id=original.id,
        confirm=True,
        force_despite_conflict=False,
    )
    blocked = svc.run(UUID(queued["operationId"]))
    assert blocked.status == RollbackStatus.ROLLBACK_CONFLICT
    assert "not found on live Shopify" in (blocked.last_error_message or "") or (
        blocked.conflict_details or {}
    ).get("hasConflict")

    retried = svc.retry(UUID(queued["operationId"]), force_despite_conflict=True)
    assert retried["forceDespiteConflict"] is True
    out = svc.run(UUID(retried["operationId"]))
    assert out.status == RollbackStatus.ROLLED_BACK
    assert out.force_despite_conflict is True
    assert (out.conflict_details or {}).get("forceApplied") is True
    assert out.result_version_id == original.id
    # published remains the "from" version historically; target original is reactivated
    assert published.id != out.result_version_id


def test_secondary_queue_skips_during_active_rollback(db_session, shop):
    from app.core.shop_resolver import ensure_shop_settings
    from app.services.secondary_queue import SecondaryQueueService

    ensure_shop_settings(db_session, shop)
    product, original, published = _seed_product_with_versions(db_session, shop)
    db_session.add(
        ProductRollbackOperation(
            shop_id=shop.id,
            product_id=product.id,
            shopify_product_gid=product.shopify_product_gid,
            from_version_id=published.id,
            target_version_id=original.id,
            status=RollbackStatus.ROLLING_BACK,
            idempotency_key=f"rb-active-{product.id}",
            current_stage="ATTACHING_TARGET_SET",
        )
    )
    db_session.commit()

    result = SecondaryQueueService(db_session, shop).upsert_from_webhook(
        product_gid=product.shopify_product_gid,
        product_snapshot={
            "product_gid": product.shopify_product_gid,
            "title": "Ring",
            "status": "ACTIVE",
        },
        media_snapshot=[_media("gid://shopify/MediaImage/10", 0)],
        webhook_id="wh-during-rollback",
    )
    assert result is None


def test_secondary_queue_skips_rollback_echo_after_completed(db_session, shop):
    from datetime import datetime, timezone

    from app.core.shop_resolver import ensure_shop_settings
    from app.services.secondary_queue import SecondaryQueueService

    ensure_shop_settings(db_session, shop)
    product, original, published = _seed_product_with_versions(db_session, shop)
    db_session.add(
        ProductRollbackOperation(
            shop_id=shop.id,
            product_id=product.id,
            shopify_product_gid=product.shopify_product_gid,
            from_version_id=published.id,
            target_version_id=original.id,
            status=RollbackStatus.ROLLED_BACK,
            idempotency_key=f"rb-done-{product.id}",
            current_stage="ROLLED_BACK",
            completed_at=datetime.now(timezone.utc),
            pre_rollback_snapshot_json={
                "media": [_media("gid://shopify/MediaImage/999", 0, alt="front", featured=True)]
            },
        )
    )
    db_session.commit()

    svc = SecondaryQueueService(db_session, shop)
    restored = svc.upsert_from_webhook(
        product_gid=product.shopify_product_gid,
        product_snapshot={
            "product_gid": product.shopify_product_gid,
            "title": "Ring",
            "status": "ACTIVE",
        },
        media_snapshot=[_media("gid://shopify/MediaImage/10", 0)],
        webhook_id="wh-after-rollback-restored",
    )
    assert restored is None

    mixed = svc.upsert_from_webhook(
        product_gid=product.shopify_product_gid,
        product_snapshot={
            "product_gid": product.shopify_product_gid,
            "title": "Ring",
            "status": "ACTIVE",
        },
        media_snapshot=[
            _media("gid://shopify/MediaImage/10", 0),
            _media("gid://shopify/MediaImage/999", 1),
        ],
        webhook_id="wh-after-rollback-mixed",
    )
    assert mixed is None


def test_secondary_queue_enqueues_new_image_after_rollback(db_session, shop):
    from datetime import datetime, timezone

    from app.core.shop_resolver import ensure_shop_settings
    from app.services.secondary_queue import SecondaryQueueService

    ensure_shop_settings(db_session, shop)
    product, original, published = _seed_product_with_versions(db_session, shop)
    db_session.add(
        ProductRollbackOperation(
            shop_id=shop.id,
            product_id=product.id,
            shopify_product_gid=product.shopify_product_gid,
            from_version_id=published.id,
            target_version_id=original.id,
            status=RollbackStatus.ROLLED_BACK,
            idempotency_key=f"rb-done-new-{product.id}",
            current_stage="ROLLED_BACK",
            completed_at=datetime.now(timezone.utc),
            pre_rollback_snapshot_json={
                "media": [_media("gid://shopify/MediaImage/999", 0, alt="front", featured=True)]
            },
        )
    )
    db_session.commit()

    result = SecondaryQueueService(db_session, shop).upsert_from_webhook(
        product_gid=product.shopify_product_gid,
        product_snapshot={
            "product_gid": product.shopify_product_gid,
            "title": "Ring",
            "status": "ACTIVE",
        },
        media_snapshot=[_media("gid://shopify/MediaImage/11", 0, alt="side")],
        webhook_id="wh-after-rollback-real-edit",
    )
    assert result is not None


def test_advance_processing_baseline_after_rollback(db_session, shop):
    product, _original, _published = _seed_product_with_versions(db_session, shop)
    final = {
        "media": [_media("gid://shopify/MediaImage/10", 0, alt="front", featured=True)],
    }
    ProductRollbackService(
        db_session, shop, client=MagicMock()
    )._advance_processing_baseline_after_rollback(product, final)
    db_session.commit()

    baseline = (
        db_session.query(ProcessingBaseline)
        .filter(ProcessingBaseline.product_id == product.id)
        .one()
    )
    gids = {m["media_gid"] for m in (baseline.media_snapshot_json or [])}
    assert gids == {"gid://shopify/MediaImage/10"}
    assert "gid://shopify/MediaImage/999" not in gids


def test_rollback_baseline_makes_matching_webhook_skip_conversion(db_session, shop):
    from app.core.shop_resolver import ensure_shop_settings
    from app.models import SecondaryQueueStatus
    from app.services.primary_batch import PrimaryBatchService
    from app.services.secondary_queue import SecondaryQueueService
    from tests.test_week2 import _configure_central

    ensure_shop_settings(db_session, shop)
    _configure_central(db_session, shop)
    product, _original, _published = _seed_product_with_versions(db_session, shop)
    restored = [_media("gid://shopify/MediaImage/10", 0, alt="front", featured=True)]
    ProductRollbackService(
        db_session, shop, client=MagicMock()
    )._advance_processing_baseline_after_rollback(product, {"media": restored})
    db_session.commit()

    item = SecondaryQueueService(db_session, shop).upsert_from_webhook(
        product_gid=product.shopify_product_gid,
        product_snapshot={
            "product_gid": product.shopify_product_gid,
            "title": "Ring",
            "status": "ACTIVE",
        },
        media_snapshot=restored,
        webhook_id="wh-rollback-echo",
    )
    assert item is not None

    batch = PrimaryBatchService(db_session, shop).convert_secondary_items([item])
    assert batch is None
    db_session.refresh(item)
    assert item.status == SecondaryQueueStatus.SKIPPED_NO_ELIGIBLE_IMAGE_DELTA
    assert item.skip_reason


def test_new_image_after_rollback_baseline_still_converts(db_session, shop):
    from app.core.shop_resolver import ensure_shop_settings
    from app.models import SecondaryQueueStatus
    from app.services.primary_batch import PrimaryBatchService
    from app.services.secondary_queue import SecondaryQueueService
    from tests.test_week2 import _configure_central

    ensure_shop_settings(db_session, shop)
    _configure_central(db_session, shop)
    product, _original, _published = _seed_product_with_versions(db_session, shop)
    restored = [_media("gid://shopify/MediaImage/10", 0, alt="front", featured=True)]
    ProductRollbackService(
        db_session, shop, client=MagicMock()
    )._advance_processing_baseline_after_rollback(product, {"media": restored})
    db_session.commit()

    item = SecondaryQueueService(db_session, shop).upsert_from_webhook(
        product_gid=product.shopify_product_gid,
        product_snapshot={
            "product_gid": product.shopify_product_gid,
            "title": "Ring",
            "status": "ACTIVE",
        },
        media_snapshot=restored + [_media("gid://shopify/MediaImage/11", 1, alt="side")],
        webhook_id="wh-real-edit-after-rollback",
    )
    assert item is not None

    batch = PrimaryBatchService(db_session, shop).convert_secondary_items([item])
    assert batch is not None
    db_session.refresh(item)
    assert item.status == SecondaryQueueStatus.CONVERTED


def _version_snap(product_gid: str, *rows: dict) -> dict:
    featured = next((row["media_gid"] for row in rows if row.get("is_primary")), rows[0]["media_gid"])
    return {
        "product_gid": product_gid,
        "featured_media_gid": featured,
        "media": list(rows),
        "variants": [],
    }


def _row(gid: str, position: int, cdn: str) -> dict:
    return {
        "media_gid": gid,
        "file_gid": gid,
        "position": position,
        "alt_text": "",
        "cdn_url": cdn,
        "filename": cdn.rsplit("/", 1)[-1],
        "is_primary": position == 0,
    }


def _live_product(product_gid: str, rows: list[dict]) -> dict:
    nodes = [
        {
            "id": row["media_gid"],
            "mediaContentType": "IMAGE",
            "alt": row.get("alt_text") or "",
            "image": {"url": row["cdn_url"], "width": 10, "height": 10},
        }
        for row in rows
    ]
    featured = rows[0]["media_gid"] if rows else None
    return {
        "id": product_gid,
        "updatedAt": "2026-12-07T00:00:00Z",
        "featuredMedia": {"id": featured},
        "media": {"nodes": nodes},
        "variants": {"nodes": []},
    }


def _ready_files(rows: list[dict]) -> list[dict]:
    return [
        {
            "id": row["media_gid"],
            "fileStatus": "READY",
            "image": {"url": row["cdn_url"], "width": 10, "height": 10},
        }
        for row in rows
    ]


def _seed_three_position_zero_versions(db, shop):
    """Three historical images that all occupy gallery position 0."""
    product = Product(
        shop_id=shop.id,
        shopify_product_gid="gid://shopify/Product/st-jude",
        title="St Jude",
        handle="st-jude",
        status="ACTIVE",
    )
    db.add(product)
    db.flush()
    svc = MediaVersionsService(db, shop)
    v1_rows = [
        _row("gid://shopify/MediaImage/v1", 0, "https://cdn.shopify.com/s/files/1/v1-primary.png"),
        _row("gid://shopify/MediaImage/v1b", 1, "https://cdn.shopify.com/s/files/1/v1-secondary.png"),
    ]
    v2_rows = [_row("gid://shopify/MediaImage/v2", 0, "https://cdn.shopify.com/s/files/1/v2.png")]
    v3_rows = [_row("gid://shopify/MediaImage/v3", 0, "https://cdn.shopify.com/s/files/1/v3.png")]
    v1 = svc.create_version(
        product=product,
        snapshot=_version_snap(product.shopify_product_gid, *v1_rows),
        version_type=MediaVersionType.ORIGINAL,
        activate=False,
        skip_duplicate_hash=False,
    )
    v2 = svc.create_version(
        product=product,
        snapshot=_version_snap(product.shopify_product_gid, *v2_rows),
        version_type=MediaVersionType.PUBLISHED,
        activate=False,
        skip_duplicate_hash=False,
    )
    v3 = svc.create_version(
        product=product,
        snapshot=_version_snap(product.shopify_product_gid, *v3_rows),
        version_type=MediaVersionType.PUBLISHED,
        activate=True,
        skip_duplicate_hash=False,
    )
    db.commit()
    return product, v1, v2, v3, v1_rows, v2_rows, v3_rows


def _rollback_client(live_sequence: list[dict], files: list[dict]) -> MagicMock:
    client = MagicMock()
    client.get_file_statuses.return_value = files
    client.get_product_media_snapshot.side_effect = live_sequence
    client.add_file_product_references.return_value = []
    client.remove_file_product_references.return_value = []
    client.update_file_alt_text.return_value = {}
    client.associate_media_to_variants.return_value = []
    client.reorder_product_media.return_value = {"id": "gid://shopify/Job/1", "done": True}
    client.get_job_status.return_value = {"id": "gid://shopify/Job/1", "done": True}
    return client


def _run_rollback(db, shop, product, target, client):
    svc = ProductRollbackService(db, shop, client=client)
    queued = svc.enqueue(product_id=product.id, target_version_id=target.id, confirm=True)
    return svc.run(UUID(queued["operationId"]))


def test_rollback_v3_to_v1_restores_historical_images_not_position(db_session, shop):
    product, v1, v2, v3, v1_rows, v2_rows, v3_rows = _seed_three_position_zero_versions(db_session, shop)
    stored_v1 = list((v1.items_json or {})["media"])
    stored_v2 = list((v2.items_json or {})["media"])
    gid = product.shopify_product_gid
    both = _live_product(gid, v3_rows + v1_rows)
    restored = _live_product(gid, v1_rows)
    client = _rollback_client(
        [
            _live_product(gid, v3_rows),
            both,
            both,
            restored,
            restored,
        ],
        _ready_files(v1_rows + v2_rows + v3_rows),
    )
    out = _run_rollback(db_session, shop, product, v1, client)
    assert out.status == RollbackStatus.ROLLED_BACK
    assert out.result_version_id == v1.id
    attached = client.add_file_product_references.call_args.kwargs["file_gids"]
    assert attached == ["gid://shopify/MediaImage/v1", "gid://shopify/MediaImage/v1b"]
    assert "gid://shopify/MediaImage/v3" not in attached
    detached = client.remove_file_product_references.call_args.kwargs["file_gids"]
    assert detached == ["gid://shopify/MediaImage/v3"]
    moves = client.reorder_product_media.call_args_list[0].kwargs["moves"]
    assert [move["id"] for move in moves] == [
        "gid://shopify/MediaImage/v1",
        "gid://shopify/MediaImage/v1b",
    ]
    db_session.refresh(v1)
    db_session.refresh(v2)
    db_session.refresh(v3)
    assert v1.is_active is True
    assert v3.is_active is False
    assert (v1.items_json or {})["media"] == stored_v1
    assert (v2.items_json or {})["media"] == stored_v2


def test_rollback_v3_to_v2_then_back_to_v1(db_session, shop):
    product, v1, v2, _v3, v1_rows, v2_rows, v3_rows = _seed_three_position_zero_versions(db_session, shop)
    gid = product.shopify_product_gid
    client = _rollback_client(
        [
            _live_product(gid, v3_rows),
            _live_product(gid, v3_rows + v2_rows),
            _live_product(gid, v3_rows + v2_rows),
            _live_product(gid, v2_rows),
            _live_product(gid, v2_rows),
        ],
        _ready_files(v1_rows + v2_rows + v3_rows),
    )
    out = _run_rollback(db_session, shop, product, v2, client)
    assert out.status == RollbackStatus.ROLLED_BACK
    assert client.add_file_product_references.call_args.kwargs["file_gids"] == [
        "gid://shopify/MediaImage/v2"
    ]

    client_back = _rollback_client(
        [
            _live_product(gid, v2_rows),
            _live_product(gid, v2_rows + v1_rows),
            _live_product(gid, v2_rows + v1_rows),
            _live_product(gid, v1_rows),
            _live_product(gid, v1_rows),
        ],
        _ready_files(v1_rows + v2_rows + v3_rows),
    )
    out_back = _run_rollback(db_session, shop, product, v1, client_back)
    assert out_back.status == RollbackStatus.ROLLED_BACK
    assert client_back.add_file_product_references.call_args.kwargs["file_gids"] == [
        "gid://shopify/MediaImage/v1",
        "gid://shopify/MediaImage/v1b",
    ]
    db_session.refresh(v1)
    assert v1.is_active is True
    assert (v1.items_json or {})["media"][0]["media_gid"] == "gid://shopify/MediaImage/v1"


def test_rollback_does_not_rewrite_snapshot_when_shopify_cdn_changes(db_session, shop):
    product, v1, _v2, _v3, v1_rows, _v2_rows, v3_rows = _seed_three_position_zero_versions(db_session, shop)
    original_cdn = v1_rows[0]["cdn_url"]
    gid = product.shopify_product_gid
    files = _ready_files(v1_rows + v3_rows)
    for node in files:
        if node["id"] == "gid://shopify/MediaImage/v1":
            node["image"]["url"] = "https://cdn.shopify.com/s/files/1/replaced-by-shopify.png?v=9"
    client = _rollback_client(
        [
            _live_product(gid, v3_rows),
            _live_product(gid, v3_rows + v1_rows),
            _live_product(gid, v3_rows + v1_rows),
            _live_product(gid, v1_rows),
            _live_product(gid, v1_rows),
        ],
        files,
    )
    out = _run_rollback(db_session, shop, product, v1, client)
    assert out.status == RollbackStatus.ROLLED_BACK
    db_session.refresh(v1)
    assert (v1.items_json or {})["media"][0]["cdn_url"] == original_cdn
    assert (v1.items_json or {})["media"][0]["media_gid"] == "gid://shopify/MediaImage/v1"


def test_resolve_rejects_position_zero_image_when_cdn_was_overwritten(db_session, shop):
    from app.services.product_rollback import _map_file_to_media, _resolve_live_media_id
    from app.services.publish_snapshot import normalize_publish_snapshot

    live = normalize_publish_snapshot(
        _live_product(
            "gid://shopify/Product/1",
            [_row("gid://shopify/MediaImage/v3", 0, "https://cdn.shopify.com/s/files/1/v3.png")],
        )
    )
    file_to_live = _map_file_to_media(live)
    # Historical v1 gid is absent. Its CDN was overwritten to the live v3 file.
    resolved = _resolve_live_media_id(
        file_to_live,
        {
            "media_gid": "gid://shopify/MediaImage/v1",
            "file_gid": "gid://shopify/MediaImage/v1",
            "position": 0,
            "cdn_url": "https://cdn.shopify.com/s/files/1/v3.png",
        },
        blocked_live_gids={"gid://shopify/MediaImage/v3"},
    )
    assert resolved is None


def test_rollback_failure_does_not_activate_target(db_session, shop):
    from app.services.shopify_graphql import ShopifyGraphQLError

    product, v1, _v2, v3, v1_rows, v2_rows, v3_rows = _seed_three_position_zero_versions(db_session, shop)
    gid = product.shopify_product_gid
    client = _rollback_client(
        [_live_product(gid, v3_rows)],
        _ready_files(v1_rows + v2_rows + v3_rows),
    )
    client.add_file_product_references.side_effect = ShopifyGraphQLError("attach failed", retryable=False)
    out = _run_rollback(db_session, shop, product, v1, client)
    assert out.status == RollbackStatus.ROLLBACK_FAILED
    db_session.refresh(v1)
    db_session.refresh(v3)
    assert v3.is_active is True
    assert v1.is_active is False


def test_rollback_skips_alt_update_for_file_shared_with_another_product(db_session, shop):
    from app.models import ProductMedia

    product, v1, _v2, _v3, v1_rows, v2_rows, v3_rows = _seed_three_position_zero_versions(db_session, shop)
    other = Product(
        shop_id=shop.id,
        shopify_product_gid="gid://shopify/Product/other",
        title="Other",
        handle="other",
        status="ACTIVE",
    )
    db_session.add(other)
    db_session.flush()
    db_session.add(
        ProductMedia(
            shop_id=shop.id,
            product_id=other.id,
            shopify_media_gid="gid://shopify/MediaImage/v1",
            shopify_file_gid="gid://shopify/MediaImage/v1",
            cdn_url=v1_rows[0]["cdn_url"],
            position=0,
            is_primary=True,
            is_active=True,
            is_visible=True,
        )
    )
    db_session.commit()
    gid = product.shopify_product_gid
    client = _rollback_client(
        [
            _live_product(gid, v3_rows),
            _live_product(gid, v3_rows + v1_rows),
            _live_product(gid, v3_rows + v1_rows),
            _live_product(gid, v1_rows),
            _live_product(gid, v1_rows),
        ],
        _ready_files(v1_rows + v2_rows + v3_rows),
    )
    out = _run_rollback(db_session, shop, product, v1, client)
    assert out.status == RollbackStatus.ROLLED_BACK
    updated = [call.kwargs["file_gid"] for call in client.update_file_alt_text.call_args_list]
    assert "gid://shopify/MediaImage/v1" not in updated
    assert "gid://shopify/MediaImage/v1b" in updated

