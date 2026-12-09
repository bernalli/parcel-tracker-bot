from pathlib import Path

from parcel_tracker.maps.geocoder import Geocoder


def _geo() -> Geocoder:
    ds = Path(__file__).resolve().parents[2] / "fixtures" / "maps" / "cities_tiny.tsv"
    return Geocoder(dataset_path=ds)


def test_geocode_primary_english_name() -> None:
    result = _geo().geocode("Milan, IT")
    assert result is not None
    assert round(result[0], 2) == 45.46


def test_geocode_local_alternate_name() -> None:
    # "Milano" is an alternate name, not the GeoNames primary "Milan"
    result = _geo().geocode("Milano, IT")
    assert result is not None
    assert round(result[0], 2) == 45.46


def test_geocode_alternate_without_country() -> None:
    assert _geo().geocode("Roma") is not None


def test_geocode_unknown_returns_none() -> None:
    assert _geo().geocode("Atlantis, XX") is None


def test_geocode_none_input() -> None:
    assert _geo().geocode(None) is None


def test_geocode_primary_name_beats_foreign_alternate(tmp_path: Path) -> None:
    tsv = tmp_path / "cities.tsv"
    tsv.write_text(
        "\n".join(
            [
                "BigTown\tBigTown\tVenice\t40.0\t-80.0\tUS",
                "Venice\tVenice\tVenezia\t45.43\t12.33\tIT",
            ]
        ),
        encoding="utf-8",
    )
    geo = Geocoder(dataset_path=tsv)
    assert geo.geocode("Venice") == (45.43, 12.33)


def test_geocode_supports_italian_province_code(tmp_path: Path) -> None:
    tsv = tmp_path / "cities.tsv"
    tsv.write_text("Rome\tRome\tRoma\t41.9\t12.5\tIT\n", encoding="utf-8")
    geo = Geocoder(dataset_path=tsv)
    assert geo.geocode("Roma, RM") == (41.9, 12.5)


def test_geocode_us_state_overlap_prefers_us_city_and_keeps_italy_fallback(tmp_path: Path) -> None:
    tsv = tmp_path / "cities.tsv"
    tsv.write_text(
        "\n".join(
            [
                "Venice\tVenice\tVenezia\t45.43\t12.33\tIT",
                "Cagliari\tCagliari\t\t39.23\t9.12\tIT",
                "Venice\tVenice\t\t33.99\t-118.46\tUS",
            ]
        ),
        encoding="utf-8",
    )
    geo = Geocoder(dataset_path=tsv)
    assert geo.geocode("Venice, CA") == (33.99, -118.46)
    assert geo.geocode("Cagliari, CA") == (39.23, 9.12)
    assert geo.geocode("Venice, VE, IT") == (45.43, 12.33)
