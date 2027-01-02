"""Unit tests for pseudo_etf_service — CRUD, constituents, note, annotations."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.domain import AssetRef
from app.models import Asset
from app.models.pseudo_etf import PseudoETF, PseudoEtfAnnotation, PseudoEtfNote
from app.services.pseudo_etf_service import (
    add_constituents,
    create_annotation,
    create_pseudo_etf,
    delete_annotation,
    get_note,
    remove_constituent,
    upsert_note,
)

pytestmark = pytest.mark.asyncio(loop_scope="function")

# Patch where the name is bound (top-level import in pseudo_etf_service)
_PATCH_GET_ETF = "app.services.pseudo_etf_service.get_pseudo_etf"


def _make_etf(**overrides) -> PseudoETF:
    from datetime import date, datetime

    defaults = dict(id=1, name="Quantum", base_date=date(2025, 1, 1), base_value=100.0)
    defaults.update(overrides)
    etf = MagicMock(spec=PseudoETF)
    for k, v in defaults.items():
        setattr(etf, k, v)
    etf.constituents = []
    etf.created_at = datetime(2025, 1, 1)
    return etf


def _make_asset(id: int, symbol: str) -> Asset:
    from tests.helpers import make_mock_asset

    return make_mock_asset(symbol=symbol, id=id)


@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_create_duplicate_name_raises_400(MockRepo):
    db = AsyncMock()
    mock_repo = MockRepo.return_value
    mock_repo.get_by_name = AsyncMock(return_value=_make_etf())

    from fastapi import HTTPException

    with pytest.raises(HTTPException) as exc_info:
        await create_pseudo_etf(db, name="Quantum", base_date="2025-01-01")
    assert exc_info.value.status_code == 400


@patch("app.services.pseudo_etf_service.sync_asset_prices", new_callable=AsyncMock)
@patch("app.services.pseudo_etf_service.PriceRepository")
@patch("app.services.pseudo_etf_service.AssetRepository")
@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_add_constituents_skips_duplicates(MockPetfRepo, MockAssetRepo, MockPriceRepo, mock_sync):
    db = AsyncMock()
    etf = _make_etf()
    existing_asset = _make_asset(1, "AAPL")
    new_asset = _make_asset(2, "MSFT")
    etf.constituents = [existing_asset]

    mock_petf_repo = MockPetfRepo.return_value
    mock_petf_repo.save = AsyncMock(return_value=etf)
    mock_asset_repo = MockAssetRepo.return_value
    mock_asset_repo.get_by_ids = AsyncMock(return_value=[existing_asset, new_asset])
    # MSFT already has price data
    MockPriceRepo.return_value.get_last_dates = AsyncMock(return_value={2: "2025-06-01"})

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock, return_value=etf):
        await add_constituents(db, etf_id=1, asset_ids=[1, 2])

    assert new_asset in etf.constituents
    mock_petf_repo.save.assert_awaited_once()
    mock_sync.assert_not_awaited()


@patch("app.services.pseudo_etf_service.sync_asset_prices", new_callable=AsyncMock)
@patch("app.services.pseudo_etf_service.PriceRepository")
@patch("app.services.pseudo_etf_service.AssetRepository")
@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_add_constituents_syncs_prices_for_asset_without_data(
    MockPetfRepo, MockAssetRepo, MockPriceRepo, mock_sync
):
    db = AsyncMock()
    etf = _make_etf()
    new_asset = _make_asset(5, "AVAV")
    etf.constituents = []

    mock_petf_repo = MockPetfRepo.return_value
    mock_petf_repo.save = AsyncMock(return_value=etf)
    MockAssetRepo.return_value.get_by_ids = AsyncMock(return_value=[new_asset])
    # AVAV has no price data — missing from get_last_dates result
    MockPriceRepo.return_value.get_last_dates = AsyncMock(return_value={})
    mock_sync.return_value = 500

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock, return_value=etf):
        await add_constituents(db, etf_id=1, asset_ids=[5])

    assert new_asset in etf.constituents
    mock_sync.assert_awaited_once_with(db, AssetRef.of(new_asset), period="5y")


@patch("app.services.pseudo_etf_service.sync_asset_prices", new_callable=AsyncMock)
@patch("app.services.pseudo_etf_service.PriceRepository")
@patch("app.services.pseudo_etf_service.AssetRepository")
@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_add_constituents_goes_on_past_a_symbol_without_data(
    MockPetfRepo, MockAssetRepo, MockPriceRepo, mock_sync
):
    db = AsyncMock()
    etf = _make_etf()
    assets = [_make_asset(5, "NODATA"), _make_asset(6, "AVAV")]
    MockPetfRepo.return_value.save = AsyncMock(return_value=etf)
    MockAssetRepo.return_value.get_by_ids = AsyncMock(return_value=assets)
    MockPriceRepo.return_value.get_last_dates = AsyncMock(return_value={})
    mock_sync.side_effect = [ValueError("No data"), 500]

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock, return_value=etf):
        assert await add_constituents(db, etf_id=1, asset_ids=[5, 6]) is etf

    mock_sync.assert_awaited_with(db, AssetRef.of(assets[1]), period="5y")


@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_remove_constituent_not_found_raises_404(MockRepo):
    db = AsyncMock()
    etf = _make_etf()
    etf.constituents = []

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock, return_value=etf):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            await remove_constituent(db, etf_id=1, asset_id=999)
        assert exc_info.value.status_code == 404


@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_get_note_empty_returns_default(MockRepo):
    db = AsyncMock()
    etf = _make_etf()

    mock_repo = MockRepo.return_value
    mock_repo.get_note = AsyncMock(return_value=None)

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock, return_value=etf):
        result = await get_note(db, etf_id=1)

    assert result.content == ""


@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_upsert_note_creates_new(MockRepo):
    db = AsyncMock()
    mock_repo = MockRepo.return_value
    note = MagicMock(spec=PseudoEtfNote)
    note.content = "New note"
    mock_repo.upsert_note = AsyncMock(return_value=note)

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock):
        result = await upsert_note(db, etf_id=1, content="New note")

    mock_repo.upsert_note.assert_awaited_once_with(1, "New note")
    assert result.content == "New note"


@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_create_annotation(MockRepo):
    db = AsyncMock()
    mock_repo = MockRepo.return_value
    annotation = MagicMock(spec=PseudoEtfAnnotation)
    mock_repo.create_annotation = AsyncMock(return_value=annotation)

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock):
        await create_annotation(db, etf_id=1, date="2025-01-15", title="Event")

    mock_repo.create_annotation.assert_awaited_once()


@patch("app.services.pseudo_etf_service.PseudoEtfRepository")
async def test_delete_annotation_not_found_raises_404(MockRepo):
    db = AsyncMock()
    mock_repo = MockRepo.return_value
    mock_repo.get_annotation = AsyncMock(return_value=None)

    with patch(_PATCH_GET_ETF, new_callable=AsyncMock):
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc_info:
            await delete_annotation(db, etf_id=1, annotation_id=999)
        assert exc_info.value.status_code == 404
