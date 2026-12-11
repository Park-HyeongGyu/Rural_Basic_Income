"""Execute the checked-in cleaning SQL against session-local PostgreSQL tables.

Set RBI_TEST_POSTGRES_DSN to opt in. All raw/clean fixtures are in pg_temp;
the connected database's persistent research tables are never written.
"""

from __future__ import annotations

import csv
import os
import re
from collections import defaultdict
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from rural_basic_income.worker.sources.migration_od_schema import RAW_COLUMNS
from rural_basic_income.worker.sources.local_currency import RAW_COLUMNS as LC_RAW_COLUMNS


ROOT = Path(__file__).resolve().parents[1]
DATASETS = ("household", "population", "mover", "electricity")
KOSIS_REGION_COLUMNS = ("시점", "C행정구역(시군구)별", "행정구역(시군구)별")
SOURCE_COLUMNS = {
    "household": (*KOSIS_REGION_COLUMNS, "세대수 (세대)"),
    "population": (
        *KOSIS_REGION_COLUMNS,
        "연령별", "총인구수 (명)", "남자인구수 (명)", "여자인구수 (명)",
    ),
    "mover": (
        *KOSIS_REGION_COLUMNS, "성별", "연령별", "시도내이동-시군구내 (명)",
        "시도내이동-시군구간 전입 (명)", "시도내이동-시군구간 전출 (명)",
        "시도간전입 (명)", "시도간전출 (명)",
    ),
    "electricity": (
        "year", "month", "metro", "city", "cntr", "custCnt",
        "powerUsage", "bill", "unitCost", "cntrPwr",
    ),
    "migration_od": RAW_COLUMNS,
    "local_currency": LC_RAW_COLUMNS,
}
OUTCOMES = {
    "household": "household",
    "population": "population",
    "mover": "inflow",
    "electricity": "power_usage",
}
OLD_REGIONS = (
    ("29140", "서구", 3), ("46770", "고흥군", 5), ("26140", "서구", 7),
    ("28110", "중구", 11), ("28140", "동구", 13), ("28260", "서구", 17),
)
NEW_REGIONS = (
    ("12240", "서  구", 3), ("12740", "고흥군", 5), ("26140", "서구", 7),
    ("28155", "영종구", 11), ("28125", "제물포구", 13),
    ("28275", "서해구", 8), ("28290", "검단구", 9),
)
EXPECTED_REGIONS = {
    ("광주", "서구"), ("전남", "고흥군"), ("부산", "서구"),
    ("인천", "중구"), ("인천", "동구"), ("인천", "서구"),
}


@pytest.fixture
def pg_connection():
    dsn = os.environ.get("RBI_TEST_POSTGRES_DSN")
    if not dsn:
        pytest.skip("Set RBI_TEST_POSTGRES_DSN to run PostgreSQL cleaning SQL tests")
    dsn = dsn.replace("postgresql+psycopg://", "postgresql://", 1)
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as connection:
        connection.execute("SET statement_timeout = '30s'")
        connection.execute("SET search_path TO pg_temp")
        connection.execute(
            "CREATE TEMP TABLE region_merge_key ("
            "region_sido text, region_sigungu text, is_gun smallint, "
            "PRIMARY KEY (region_sido, region_sigungu))"
        )
        resource = ROOT / "src/rural_basic_income/worker/resources/region_merge_key.csv"
        with resource.open(encoding="utf-8-sig", newline="") as source:
            with connection.cursor() as cursor:
                cursor.executemany(
                    "INSERT INTO region_merge_key VALUES (%s, %s, %s)",
                    [
                        (row["region_sido"], row["region_sigungu"], int(row["is_gun"]))
                        for row in csv.DictReader(source)
                    ],
                )
        yield connection
        connection.rollback()


def create_raw(connection, dataset):
    columns = sql.SQL(", ").join(
        sql.SQL("{} text DEFAULT '0'").format(sql.Identifier(name))
        for name in SOURCE_COLUMNS[dataset]
    )
    connection.execute(
        sql.SQL("CREATE TEMP TABLE {} ({})").format(sql.Identifier(dataset), columns)
    )


def insert_raw(connection, dataset, row):
    connection.execute(
        sql.SQL("INSERT INTO pg_temp.{} ({}) VALUES ({})").format(
            sql.Identifier(dataset),
            sql.SQL(", ").join(map(sql.Identifier, row)),
            sql.SQL(", ").join(sql.Placeholder() for _ in row),
        ),
        [str(value) for value in row.values()],
    )


def insert_region(connection, dataset, period, code, name, value):
    if dataset == "electricity":
        metro = {
            "12": "전남광주통합특별시", "29": "광주광역시", "46": "전라남도",
            "26": "부산광역시", "28": "인천광역시",
        }[code[:2]]
        row = dict(
            year=period[:4], month=period[4:], metro=metro, city=name,
            cntr="일반용", custCnt=value, powerUsage=value * 10,
            bill=value * 20, unitCost=2, cntrPwr=value * 2,
        )
    else:
        row = dict(zip(KOSIS_REGION_COLUMNS, (period, code, name)))
        if dataset == "household":
            row["세대수 (세대)"] = value
        elif dataset == "population":
            row.update({
                "연령별": "계", "총인구수 (명)": value,
                "남자인구수 (명)": value, "여자인구수 (명)": 0,
            })
        else:
            row.update({
                "성별": "계", "연령별": "계", "시도내이동-시군구내 (명)": value,
                "시도내이동-시군구간 전입 (명)": 2 * value,
                "시도내이동-시군구간 전출 (명)": value,
                "시도간전입 (명)": 3 * value, "시도간전출 (명)": 3 * value,
            })
    insert_raw(connection, dataset, row)


def execute_clean(connection, dataset):
    statement = (ROOT / f"sql/clean/clean_{dataset}.sql").read_text(encoding="utf-8")
    statement = statement.replace("CREATE SCHEMA IF NOT EXISTS clean;", "")
    statement = statement.replace("raw.", "pg_temp.").replace("clean.", "pg_temp.")
    assert not re.search(r"\b(?:raw|raw_json|clean|metadata|saved|board)\.", statement)
    assert not re.search(r"\bCREATE\s+SCHEMA\b", statement, re.IGNORECASE)
    connection.execute(statement)


def base_rows(connection, dataset):
    return connection.execute(
        sql.SQL(
            "SELECT date, region_sido, region_sigungu, {} "
            "FROM pg_temp.{} ORDER BY 1, 2, 3"
        ).format(sql.Identifier(OUTCOMES[dataset]), sql.Identifier(f"clean_{dataset}"))
    ).fetchall()


@pytest.mark.parametrize("dataset", DATASETS)
def test_reorganization_keeps_legacy_keys_and_sums_incheon(pg_connection, dataset):
    connection = pg_connection
    create_raw(connection, dataset)
    period = "202608" if dataset == "mover" else "202607"
    for code, name, value in OLD_REGIONS:
        insert_region(connection, dataset, "202606", code, name, value)
    for code, name, value in NEW_REGIONS:
        insert_region(connection, dataset, period, code, name, value)
    if dataset in {"household", "population"}:
        insert_region(connection, dataset, period, "28114", "중구영종출장소", 9999)
    if dataset == "mover":
        # The real KOSIS response retains discontinued districts as zero rows.
        for code, name in (("28110", "중구"), ("28140", "동구"), ("28260", "서구")):
            insert_region(connection, dataset, period, code, name, 0)
    execute_clean(connection, dataset)
    rows = base_rows(connection, dataset)
    before = [(sido, name, value) for date, sido, name, value in rows if date == 202606]
    after = [(sido, name, value) for date, sido, name, value in rows if date == int(period)]
    assert after == before
    assert {(sido, name) for sido, name, _ in after} == EXPECTED_REGIONS
    multiplier = {"household": 1, "population": 1, "mover": 5, "electricity": 10}[dataset]
    assert dict(((sido, name), value) for sido, name, value in after) == {
        ("광주", "서구"): 3 * multiplier, ("전남", "고흥군"): 5 * multiplier,
        ("부산", "서구"): 7 * multiplier, ("인천", "중구"): 11 * multiplier,
        ("인천", "동구"): 13 * multiplier, ("인천", "서구"): 17 * multiplier,
    }
    if dataset in {"population", "mover"}:
        for suffix in ("_sex", "_age", "_sex_age"):
            keys = connection.execute(
                sql.SQL(
                    "SELECT DISTINCT region_sido, region_sigungu FROM pg_temp.{}"
                ).format(sql.Identifier(f"clean_{dataset}{suffix}"))
            ).fetchall()
            assert set(keys) == EXPECTED_REGIONS
    execute_clean(connection, dataset)
    assert base_rows(connection, dataset) == rows

    # Changed raw data must not overwrite an existing clean month implicitly.
    # Deleting the requested clean month models the explicit rebuild boundary.
    if dataset == "electricity":
        connection.execute(
            "DELETE FROM pg_temp.electricity WHERE year=%s AND month=%s "
            "AND metro='전남광주통합특별시' AND city=%s",
            (period[:4], period[4:], "서  구"),
        )
    else:
        connection.execute(
            sql.SQL(
                'DELETE FROM pg_temp.{} WHERE "시점"=%s '
                'AND "C행정구역(시군구)별"=%s'
            ).format(sql.Identifier(dataset)),
            (period, "12240"),
        )
    insert_region(connection, dataset, period, "12240", "서  구", 30)
    execute_clean(connection, dataset)
    assert base_rows(connection, dataset) == rows
    suffixes = (
        ("", "_sex", "_age", "_sex_age")
        if dataset in {"population", "mover"} else ("",)
    )
    for suffix in suffixes:
        connection.execute(
            sql.SQL("DELETE FROM pg_temp.{} WHERE date=%s").format(
                sql.Identifier(f"clean_{dataset}{suffix}")
            ),
            (int(period),),
        )
    execute_clean(connection, dataset)
    rebuilt = base_rows(connection, dataset)
    assert [row for row in rebuilt if row[0] == 202606] == [
        row for row in rows if row[0] == 202606
    ]
    assert next(
        value for date, sido, name, value in rebuilt
        if date == int(period) and (sido, name) == ("광주", "서구")
    ) == 30 * multiplier


@pytest.mark.parametrize("dataset", DATASETS)
@pytest.mark.parametrize("ambiguous", (False, True))
def test_integrated_region_guard_rolls_back_the_dataset(
    pg_connection, dataset, ambiguous,
):
    connection = pg_connection
    create_raw(connection, dataset)
    insert_region(connection, dataset, "202606", "29140", "서구", 3)
    execute_clean(connection, dataset)
    before = base_rows(connection, dataset)
    if ambiguous:
        connection.execute("INSERT INTO region_merge_key VALUES ('전남', '서구', 0)")
    insert_region(
        connection, dataset, "202607", "12240",
        "서구" if ambiguous else "미매핑구", 5,
    )
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        execute_clean(connection, dataset)
    assert caught.value.diag.constraint_name == f"no_unmapped_{dataset}_integrated_region"
    connection.rollback()
    assert base_rows(connection, dataset) == before


def insert_od(connection, period, origin, destination, value):
    origin_sido, origin_name, origin_code = origin
    destination_sido, destination_name, destination_code = destination
    insert_raw(connection, "migration_od", dict(
        statsYm=period, mvtCtpvNm=origin_sido, mvtSggNm=origin_name,
        mvtAdmmCd=origin_code, mvinCtpvNm=destination_sido,
        mvinSggNm=destination_name, mvinAdmmCd=destination_code,
        totNmprCnt=value, maleNmprCnt=value, femlNmprCnt=0, male0AgeNmprCnt=value,
    ))


def test_od_maps_both_ends_and_preserves_internal_move_exclusion(pg_connection):
    connection = pg_connection
    create_raw(connection, "migration_od")
    for period, merged in (("202606", False), ("202607", True)):
        gwangju = (
            "전남광주통합특별시" if merged else "광주광역시",
            "서  구" if merged else "서구", "1224000000" if merged else "2914000000",
        )
        jeonnam = (
            "전남광주통합특별시" if merged else "전라남도",
            "고흥군", "1274000000" if merged else "4677000000",
        )
        insert_od(connection, period, gwangju, jeonnam, 3)
        insert_od(connection, period, jeonnam, gwangju, 4)
        insert_od(
            connection, period, ("서울특별시", "종로구", "1111000000"),
            ("인천광역시", "영종구" if merged else "중구", "2815500000" if merged else "2811000000"), 6,
        )
        insert_od(
            connection, period, ("인천광역시", "검단구", "2829000000"),
            ("인천광역시", "서해구", "2827500000"), 5,
        )
    execute_clean(connection, "migration_od")
    for direction, peer in (("inflow", "from"), ("outflow", "to")):
        rows = connection.execute(sql.SQL(
            "SELECT date, region_sido, region_sigungu, {}, {}, {} "
            "FROM pg_temp.{} ORDER BY 1, 2, 3, 4, 5"
        ).format(
            sql.Identifier(f"{peer}_sido"), sql.Identifier(f"{peer}_sigungu"),
            sql.Identifier(direction), sql.Identifier(f"clean_{direction}"),
        )).fetchall()
        assert [row[1:] for row in rows if row[0] == 202606] == [
            row[1:] for row in rows if row[0] == 202607
        ]
        assert sum(row[-1] for row in rows if row[0] == 202607) == 13
        assert len(rows) == 6
    assert connection.execute(
        "SELECT inflow FROM pg_temp.clean_inflow WHERE date=202607 "
        "AND region_sido='전남' AND region_sigungu='고흥군' AND from_sido='광주'"
    ).fetchone() == (3,)
    assert connection.execute(
        "SELECT outflow FROM pg_temp.clean_outflow WHERE date=202607 "
        "AND region_sido='광주' AND region_sigungu='서구' AND to_sido='전남'"
    ).fetchone() == (3,)


@pytest.mark.parametrize("side", ("origin", "destination"))
@pytest.mark.parametrize("ambiguous", (False, True))
def test_od_integrated_region_guard_preserves_previous_clean(
    pg_connection, side, ambiguous,
):
    connection = pg_connection
    create_raw(connection, "migration_od")
    seoul = ("서울특별시", "종로구", "1111000000")
    old_gwangju = ("광주광역시", "서구", "2914000000")
    insert_od(connection, "202606", seoul, old_gwangju, 3)
    execute_clean(connection, "migration_od")
    before = connection.execute("SELECT * FROM pg_temp.clean_inflow").fetchall()
    if ambiguous:
        connection.execute("INSERT INTO region_merge_key VALUES ('전남', '서구', 0)")
    merged = ("전남광주통합특별시", "서구" if ambiguous else "미매핑구", "1224000000")
    origin, destination = (merged, seoul) if side == "origin" else (seoul, merged)
    insert_od(connection, "202607", origin, destination, 5)
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        execute_clean(connection, "migration_od")
    assert caught.value.diag.constraint_name == "no_unmapped_migration_od_region"
    connection.rollback()
    assert connection.execute("SELECT * FROM pg_temp.clean_inflow").fetchall() == before


def prepare_local_currency(connection):
    create_raw(connection, "local_currency")
    connection.execute(
        "CREATE TEMP TABLE local_currency_region_code (usage_rgn_cd text PRIMARY KEY, "
        "region_sido text, region_sigungu text, drop_reason text, mapping_note text)"
    )
    path = ROOT / "src/rural_basic_income/worker/resources/local_currency_region_codes.csv"
    with path.open(encoding="utf-8-sig", newline="") as source:
        connection.cursor().executemany(
            "INSERT INTO local_currency_region_code VALUES (%s,%s,%s,%s,%s)",
            [tuple(row.values()) for row in csv.DictReader(source)],
        )


def insert_local_currency(connection, period, code, amount, count, *, sex="F", age="02"):
    insert_raw(connection, "local_currency", dict(
        crtr_ym=period, usage_rgn_cd=code, emd_cd=f"{code}001", emd_nm="",
        par_gend=sex, par_ag=age, stlm_amt=amount, stlm_nocs=count,
        card_use_amt=amount, mbl_use_amt=0, mbl_user_cnt=0,
    ))


def local_currency_rows(connection):
    return {
        suffix: connection.execute(sql.SQL("SELECT * FROM pg_temp.{} ORDER BY 1,2,3,4,5").format(
            sql.Identifier(f"clean_local_currency{suffix}"),
        )).fetchall()
        for suffix in ("", "_sex", "_age", "_sex_age")
    }


def test_local_currency_aggregation_and_explicit_month_rebuild(pg_connection):
    connection = pg_connection
    prepare_local_currency(connection)
    insert_local_currency(connection, "202606", "29140", 100, 1)
    insert_local_currency(connection, "202607", "29140", 110, 11)
    insert_local_currency(connection, "202607", "29140", 220, 22, sex="M", age="03")
    insert_local_currency(connection, "202607", "41111", 300, 3)
    insert_local_currency(connection, "202607", "41113", 400, 4)
    insert_local_currency(connection, "202607", "29000", 999999, 999999)
    execute_clean(connection, "local_currency")
    before = local_currency_rows(connection)
    assert before[""] == [
        (202606, "광주", "서구", 100, 1),
        (202607, "경기", "수원시", 700, 7),
        (202607, "광주", "서구", 330, 33),
    ]
    for suffix in ("_sex", "_age", "_sex_age"):
        all_rows = [row for row in before[suffix] if all(value == "all" for value in row[3:-2])]
        assert [row[:3] + row[-2:] for row in all_rows] == before[""]
    connection.execute("UPDATE pg_temp.local_currency SET stlm_amt='1000' WHERE crtr_ym='202607' AND usage_rgn_cd='29140'")
    execute_clean(connection, "local_currency")
    assert local_currency_rows(connection) == before
    for suffix in before:
        connection.execute(sql.SQL("DELETE FROM pg_temp.{} WHERE date=202607").format(
            sql.Identifier(f"clean_local_currency{suffix}"),
        ))
    execute_clean(connection, "local_currency")
    after = local_currency_rows(connection)
    for suffix in before:
        assert [r for r in before[suffix] if r[0] == 202606] == [r for r in after[suffix] if r[0] == 202606]
    assert (202607, "광주", "서구", 2000, 33) in after[""]


def test_unknown_local_currency_code_rolls_back_clean(pg_connection):
    connection = pg_connection
    prepare_local_currency(connection)
    insert_local_currency(connection, "202606", "29140", 100, 1)
    execute_clean(connection, "local_currency")
    before = local_currency_rows(connection)
    insert_local_currency(connection, "202607", "99999", 200, 2)
    with pytest.raises(psycopg.errors.CheckViolation) as caught:
        execute_clean(connection, "local_currency")
    assert caught.value.diag.constraint_name == "no_unmapped_local_currency_usage_rgn_cd"
    connection.rollback()
    assert local_currency_rows(connection) == before


# Explicit old/new pairs also catch reforms that change the district suffix.
LOCAL_CURRENCY_REFORM_CODES = (
    ("12110", "46110", "전남", "목포시"),
    ("12130", "46130", "전남", "여수시"),
    ("12150", "46150", "전남", "순천시"),
    ("12170", "46170", "전남", "나주시"),
    ("12190", "46230", "전남", "광양시"),
    ("12210", "29110", "광주", "동구"),
    ("12240", "29140", "광주", "서구"),
    ("12270", "29155", "광주", "남구"),
    ("12300", "29170", "광주", "북구"),
    ("12330", "29200", "광주", "광산구"),
    ("12710", "46710", "전남", "담양군"),
    ("12720", "46720", "전남", "곡성군"),
    ("12730", "46730", "전남", "구례군"),
    ("12740", "46770", "전남", "고흥군"),
    ("12750", "46780", "전남", "보성군"),
    ("12760", "46790", "전남", "화순군"),
    ("12770", "46800", "전남", "장흥군"),
    ("12780", "46810", "전남", "강진군"),
    ("12790", "46820", "전남", "해남군"),
    ("12800", "46830", "전남", "영암군"),
    ("12810", "46840", "전남", "무안군"),
    ("12820", "46860", "전남", "함평군"),
    ("12830", "46870", "전남", "영광군"),
    ("12840", "46880", "전남", "장성군"),
    ("12850", "46890", "전남", "완도군"),
    ("12860", "46900", "전남", "진도군"),
    ("12870", "46910", "전남", "신안군"),
    ("28125", "28140", "인천", "동구"),
    ("28155", "28110", "인천", "중구"),
    ("28275", "28260", "인천", "서구"),
    ("28290", "28260", "인천", "서구"),
    ("41192", "41190", "경기", "부천시"),
    ("41194", "41190", "경기", "부천시"),
    ("41196", "41190", "경기", "부천시"),
    ("41591", "41590", "경기", "화성시"),
    ("41593", "41590", "경기", "화성시"),
    ("41595", "41590", "경기", "화성시"),
    ("41597", "41590", "경기", "화성시"),
)
LOCAL_CURRENCY_NEW_PARENT_CODES = (
    "11000", "12000", "26000", "28000", "31000", "47110",
)


def test_local_currency_reform_codes_and_legacy_codes_aggregate_together(pg_connection):
    connection = pg_connection
    prepare_local_currency(connection)
    insert_local_currency(connection, "202606", "29140", 100, 1)
    execute_clean(connection, "local_currency")
    before = local_currency_rows(connection)

    expected = {suffix: defaultdict(lambda: [0, 0]) for suffix in before}
    for index, (new_code, old_code, sido, sigungu) in enumerate(
        LOCAL_CURRENCY_REFORM_CODES, start=1,
    ):
        for code, sex, age, amount, count in (
            (old_code, "F", "02", index * 10, index),
            (f" {new_code} ", "M", "03", index * 100, index * 2),
            # Identical input rows must both contribute to the sums.
            (new_code, "M", "03", index * 100, index * 2),
        ):
            insert_local_currency(connection, "202607", code, amount, count, sex=sex, age=age)
            dimensions = {
                "": (),
                "_sex": ("female" if sex == "F" else "male",),
                "_age": ("20-29" if age == "02" else "30-39",),
                "_sex_age": (
                    "female" if sex == "F" else "male",
                    "20-29" if age == "02" else "30-39",
                ),
            }
            for suffix, values in dimensions.items():
                # Each selected detail row also contributes to the all categories.
                expanded = {values}
                if suffix in {"_sex", "_age"}:
                    expanded.add(("all",))
                elif suffix == "_sex_age":
                    expanded.update({("all", values[1]), (values[0], "all"), ("all", "all")})
                for value in expanded:
                    key = (202607, sido, sigungu, *value)
                    expected[suffix][key][0] += amount
                    expected[suffix][key][1] += count

    for code in LOCAL_CURRENCY_NEW_PARENT_CODES:
        insert_local_currency(connection, "202607", code, 999999999, 999999)
    execute_clean(connection, "local_currency")
    after = local_currency_rows(connection)
    for suffix in before:
        assert [row for row in after[suffix] if row[0] == 202606] == before[suffix]
        assert sorted(row for row in after[suffix] if row[0] == 202607) == sorted(
            (*key, *totals) for key, totals in expected[suffix].items()
        )

    execute_clean(connection, "local_currency")
    assert local_currency_rows(connection) == after
