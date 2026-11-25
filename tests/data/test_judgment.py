"""Unit tests for lairs.data.judgment."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import TYPE_CHECKING

import pyarrow.parquet as pq
import pytest

from lairs.atproto.pds import RecordEnvelope
from lairs.data import judgment as judgment_mod
from lairs.data.judgment import JudgmentStudy, load_judgment_study
from lairs.records._generated.defs import AgentRef, ObjectRef
from lairs.records._generated.expression import Expression
from lairs.records._generated.judgment import (
    DecimalValue,
    ExperimentDef,
    Judgment,
    JudgmentSet,
    RegionResponse,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    import didactic.api as dx

_NOW = datetime(2026, 1, 1, tzinfo=UTC)

_STUDY = "did:plc:study"
_ITEMS = "did:plc:items"
_EXPERIMENT = f"at://{_STUDY}/pub.layers.judgment.experimentDef/x"
_SET_A = f"at://{_STUDY}/pub.layers.judgment.judgmentSet/a"
_SET_B = f"at://{_STUDY}/pub.layers.judgment.judgmentSet/b"
_ITEM_1 = f"at://{_ITEMS}/pub.layers.expression.expression/i1"
_ITEM_2 = f"at://{_ITEMS}/pub.layers.expression.expression/i2"

_EXPERIMENT_DEF_NSID = "pub.layers.judgment.experimentDef"
_JUDGMENT_SET_NSID = "pub.layers.judgment.judgmentSet"
_EXPRESSION_NSID = "pub.layers.expression.expression"


def _experiment() -> ExperimentDef:
    return ExperimentDef(
        name="Demo", taskType="ordinal-scale", scaleMin=1, scaleMax=7, createdAt=_NOW
    )


def _item(ref: str, value: int) -> Judgment:
    return Judgment(item=ObjectRef(recordRef=ref), scalarValue=value)


def _set_a() -> JudgmentSet:
    return JudgmentSet(
        agent=AgentRef(id="mturk/1", name="Worker 1"),
        judgments=(_item(_ITEM_1, 6), _item(_ITEM_2, 2)),
        experimentRef=_EXPERIMENT,
        createdAt=_NOW,
    )


def _set_b() -> JudgmentSet:
    return JudgmentSet(
        agent=AgentRef(id="mturk/2", name="Worker 2"),
        judgments=(_item(_ITEM_1, 7), _item(_ITEM_2, 3)),
        experimentRef=_EXPERIMENT,
        createdAt=_NOW,
    )


def _expression(text: str) -> Expression:
    return Expression(id=text, kind="sentence", createdAt=_NOW, text=text)


def _envelope(uri: str, model: dx.Model) -> RecordEnvelope:
    value = json.loads(model.model_dump_json())
    value["$type"] = uri.split("/")[-2]
    return RecordEnvelope(uri=uri, cid="cid", value=value)


class _FakePds:
    """A fake PDS returning canned envelopes by collection."""

    def __init__(self, by_collection: dict[str, list[RecordEnvelope]]) -> None:
        self._by = by_collection

    def list_records(
        self,
        repo: str,
        collection: str,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> Iterator[RecordEnvelope]:
        _ = (repo, limit, cursor)
        yield from self._by.get(collection, [])


def _study_fake() -> _FakePds:
    return _FakePds(
        {
            _EXPERIMENT_DEF_NSID: [_envelope(_EXPERIMENT, _experiment())],
            _JUDGMENT_SET_NSID: [
                _envelope(_SET_A, _set_a()),
                _envelope(_SET_B, _set_b()),
            ],
            _EXPRESSION_NSID: [
                _envelope(_ITEM_1, _expression("The cat sat.")),
                _envelope(_ITEM_2, _expression("Sat cat the on mat.")),
            ],
        },
    )


def test_load_judgment_study_surfaces_scale_participants_and_items() -> None:
    fake = _study_fake()
    study = load_judgment_study(_EXPERIMENT, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    assert study.scale == (1, 7)
    assert study.experiment is not None
    assert study.experiment.name == "Demo"
    assert [p.id for p in study.participants()] == ["mturk/1", "mturk/2"]
    summaries = {
        s.participant_id: s.judgment_count for s in study.participant_summaries()
    }
    assert summaries == {"mturk/1": 2, "mturk/2": 2}
    assert len(list(study.judgments())) == 4


def test_load_judgment_study_resolves_item_text_and_distributions() -> None:
    fake = _study_fake()
    study = load_judgment_study(_EXPERIMENT, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    by_text = {d.item_text: d for d in study.item_distributions()}
    assert set(by_text) == {"The cat sat.", "Sat cat the on mat."}
    first = by_text["The cat sat."]
    assert first.count == 2
    assert first.mean == pytest.approx(6.5)
    assert (first.minimum, first.maximum) == (6, 7)


def test_load_judgment_study_no_follow_refs_leaves_item_text_unresolved() -> None:
    fake = _study_fake()
    study = load_judgment_study(
        _EXPERIMENT,
        source="pds",
        pds_client=fake,  # ty: ignore[invalid-argument-type]
        follow_refs=False,
    )
    texts = {d.item_text for d in study.item_distributions()}
    assert texts == {None}
    # the raw judgments and distributions are still complete, keyed by ref.
    assert {d.item_ref for d in study.item_distributions()} == {_ITEM_1, _ITEM_2}


def test_categorical_distribution_reports_label_counts() -> None:
    study = JudgmentStudy.new()
    study.add_record(_EXPERIMENT, _experiment())
    judgments = (
        Judgment(item=ObjectRef(recordRef=_ITEM_1), categoricalValue="yes"),
        Judgment(item=ObjectRef(recordRef=_ITEM_1), categoricalValue="no"),
        Judgment(item=ObjectRef(recordRef=_ITEM_1), categoricalValue="yes"),
    )
    study.add_record(
        _SET_A,
        JudgmentSet(
            agent=AgentRef(id="mturk/1"),
            judgments=judgments,
            experimentRef=_EXPERIMENT,
            createdAt=_NOW,
        ),
    )
    distribution = next(iter(study.item_distributions()))
    assert distribution.count == 3
    assert distribution.mean is None
    assert {lc.label: lc.count for lc in distribution.label_counts} == {
        "yes": 2,
        "no": 1,
    }


def test_to_arrow_is_long_format() -> None:
    fake = _study_fake()
    study = load_judgment_study(_EXPERIMENT, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    table = study.to_arrow()
    assert table.column_names == [
        "participant_id",
        "item_ref",
        "item_text",
        "scalar_value",
        "continuous_value",
        "categorical_value",
        "confidence",
        "response_time_ms",
    ]
    assert table.num_rows == 4
    assert set(table.column("item_text").to_pylist()) == {
        "The cat sat.",
        "Sat cat the on mat.",
    }


def test_continuous_judgment_loads_and_flattens_losslessly() -> None:
    experiment = ExperimentDef(
        name="UNLI inference",
        taskType="continuous",
        createdAt=_NOW,
    )
    judgment_set = JudgmentSet(
        agent=AgentRef(id="participant-1"),
        judgments=(
            Judgment(
                item=ObjectRef(recordRef=_ITEM_1),
                continuousValue=DecimalValue(coefficient=73, exponent=-2),
            ),
            Judgment(
                item=ObjectRef(recordRef=_ITEM_2),
                scalarValue=1,
            ),
        ),
        experimentRef=_EXPERIMENT,
        createdAt=_NOW,
    )
    fake = _FakePds(
        {
            _EXPERIMENT_DEF_NSID: [_envelope(_EXPERIMENT, experiment)],
            _JUDGMENT_SET_NSID: [_envelope(_SET_A, judgment_set)],
            _EXPRESSION_NSID: [
                _envelope(_ITEM_1, _expression("A entails B.")),
                _envelope(_ITEM_2, _expression("C entails D.")),
            ],
        },
    )

    study = load_judgment_study(_EXPERIMENT, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    rows = list(study.judgments())
    assert rows[0].participant_id == "participant-1"
    assert rows[0].item_ref == _ITEM_1
    assert rows[0].item_text == "A entails B."
    assert rows[0].continuous_value == Decimal("0.73")
    assert rows[0].scalar_value is None
    assert rows[1].continuous_value is None
    assert rows[1].scalar_value == 1

    table = study.to_arrow()
    assert table.column("continuous_value").to_pylist() == ["0.73", None]
    dumped = rows[0].model_dump_json()
    assert rows[0].model_validate_json(dumped).continuous_value == Decimal("0.73")


def _study_with_responses(judgments: tuple[Judgment, ...]) -> JudgmentStudy:
    study = JudgmentStudy.new()
    study.add_record(
        _EXPERIMENT,
        ExperimentDef(name="Slider", taskType="continuous", createdAt=_NOW),
    )
    study.add_record(
        _SET_A,
        JudgmentSet(
            agent=AgentRef(id="participant-1"),
            judgments=judgments,
            experimentRef=_EXPERIMENT,
            createdAt=_NOW,
        ),
    )
    return study


def test_continuous_distribution_counts_and_summarizes_responses() -> None:
    study = _study_with_responses(
        tuple(
            Judgment(
                item=ObjectRef(recordRef=_ITEM_1),
                continuousValue=DecimalValue(coefficient=value, exponent=-2),
            )
            for value in (25, 75)
        ),
    )
    distribution = next(iter(study.item_distributions()))
    assert distribution.count == 2
    assert distribution.continuous_mean == Decimal("0.5")
    assert distribution.continuous_minimum == Decimal("0.25")
    assert distribution.continuous_maximum == Decimal("0.75")
    assert distribution.mean is None
    assert distribution.minimum is None
    assert distribution.maximum is None
    dumped = distribution.model_dump_json()
    assert distribution.model_validate_json(dumped) == distribution


def test_mixed_distribution_keeps_response_kinds_and_counts_rows_once() -> None:
    study = _study_with_responses(
        (
            _item(_ITEM_1, 2),
            Judgment(
                item=ObjectRef(recordRef=_ITEM_1),
                continuousValue=DecimalValue(coefficient=25, exponent=-2),
            ),
            Judgment(
                item=ObjectRef(recordRef=_ITEM_1),
                continuousValue=DecimalValue(coefficient=75, exponent=-2),
                categoricalValue="yes",
            ),
            Judgment(item=ObjectRef(recordRef=_ITEM_1), categoricalValue="no"),
            Judgment(item=ObjectRef(recordRef=_ITEM_1), responseTimeMs=100),
        ),
    )
    distribution = next(iter(study.item_distributions()))
    assert distribution.count == 5
    assert (distribution.mean, distribution.minimum, distribution.maximum) == (2, 2, 2)
    assert distribution.continuous_mean == Decimal("0.5")
    assert distribution.continuous_minimum == Decimal("0.25")
    assert distribution.continuous_maximum == Decimal("0.75")
    assert {label.label: label.count for label in distribution.label_counts} == {
        "yes": 1,
        "no": 1,
    }


def test_continuous_mean_rounds_only_after_exact_summation() -> None:
    study = _study_with_responses(
        tuple(
            Judgment(
                item=ObjectRef(recordRef=_ITEM_1),
                continuousValue=value,
            )
            for value in (
                DecimalValue(coefficient=1, exponent=28),
                DecimalValue(coefficient=1, exponent=0),
                DecimalValue(coefficient=-1, exponent=28),
            )
        ),
    )
    with localcontext() as context:
        context.prec = 8
        distribution = next(iter(study.item_distributions()))
    assert distribution.continuous_mean == Decimal("0.33333333")
    assert distribution.continuous_minimum == Decimal("-1e28")
    assert distribution.continuous_maximum == Decimal("1e28")


def test_continuous_distribution_materializes_decimal_text(tmp_path: Path) -> None:
    study = _study_with_responses(
        (
            Judgment(
                item=ObjectRef(recordRef=_ITEM_1),
                continuousValue=DecimalValue(
                    coefficient=123456789012345678901234567890123456789,
                    exponent=-40,
                ),
            ),
        ),
    )
    study.materialize(tmp_path)
    row = pq.read_table(tmp_path / "items.parquet").to_pylist()[0]
    assert row["count"] == 1
    assert row["continuous_minimum"] == "0.0123456789012345678901234567890123456789"
    assert row["continuous_maximum"] == row["continuous_minimum"]
    assert row["mean"] is None
    assert row["minimum"] is None
    assert row["maximum"] is None


def test_materialize_writes_queryable_views(tmp_path: Path) -> None:
    fake = _study_fake()
    study = load_judgment_study(_EXPERIMENT, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    written = study.materialize(tmp_path)
    assert {path.name for path in written} == {
        "judgments.parquet",
        "items.parquet",
        "participants.parquet",
        "region_responses.parquet",
    }
    judgments = pq.read_table(tmp_path / "judgments.parquet")
    assert judgments.num_rows == 4
    items = pq.read_table(tmp_path / "items.parquet")
    assert set(items.column("item_text").to_pylist()) == {
        "The cat sat.",
        "Sat cat the on mat.",
    }
    participants = pq.read_table(tmp_path / "participants.parquet")
    assert participants.num_rows == 2


def test_region_responses_surface_and_materialize(tmp_path: Path) -> None:
    study = JudgmentStudy.new()
    study.add_record(_EXPERIMENT, _experiment())
    study.add_record(_ITEM_1, _expression("The reader paused here."))
    judgment = Judgment(
        item=ObjectRef(recordRef=_ITEM_1),
        regionResponses=(
            RegionResponse(
                region=ObjectRef(recordRef=_ITEM_1), regionIndex=0, readingTimeMs=320
            ),
            RegionResponse(
                region=ObjectRef(recordRef=_ITEM_1),
                regionIndex=1,
                regionRole="critical",
                readingTimeMs=480,
                firstFixationMs=210,
                gazeDurationMs=410,
                goPastMs=620,
                totalTimeMs=700,
                regressionsOut=1,
                regressionsIn=2,
                fixationCount=3,
                responseTimeMs=540,
                scalarValue=5,
                categoricalValue="yes",
            ),
        ),
    )
    study.add_record(
        _SET_A,
        JudgmentSet(
            agent=AgentRef(id="m1"),
            judgments=(judgment,),
            experimentRef=_EXPERIMENT,
            createdAt=_NOW,
        ),
    )
    rows = list(study.region_responses())
    assert len(rows) == 2
    assert [row.region_index for row in rows] == [0, 1]
    assert [row.reading_time_ms for row in rows] == [320, 480]
    assert rows[0].participant_id == "m1"
    # every regionResponse measure surfaces, not just reading time.
    critical = rows[1]
    assert critical.region_role == "critical"
    assert critical.first_fixation_ms == 210
    assert critical.gaze_duration_ms == 410
    assert critical.go_past_ms == 620
    assert critical.total_time_ms == 700
    assert critical.regressions_out == 1
    assert critical.regressions_in == 2
    assert critical.fixation_count == 3
    assert critical.response_time_ms == 540
    assert critical.scalar_value == 5
    assert critical.categorical_value == "yes"
    # the region measurements materialize as their own queryable view.
    written = study.materialize(tmp_path)
    assert (tmp_path / "region_responses.parquet") in written
    table = pq.read_table(tmp_path / "region_responses.parquet")
    assert table.num_rows == 2
    assert set(table.column("reading_time_ms").to_pylist()) == {320, 480}
    assert set(table.column("region_role").to_pylist()) == {None, "critical"}
    assert set(table.column("regressions_in").to_pylist()) == {None, 2}
    assert set(table.column("categorical_value").to_pylist()) == {None, "yes"}


def test_region_responses_empty_when_absent() -> None:
    fake = _study_fake()
    study = load_judgment_study(_EXPERIMENT, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    assert list(study.region_responses()) == []


def test_judgments_carry_response_time() -> None:
    study = JudgmentStudy.new()
    study.add_record(_EXPERIMENT, _experiment())
    study.add_record(
        _SET_A,
        JudgmentSet(
            agent=AgentRef(id="m1"),
            judgments=(
                Judgment(
                    item=ObjectRef(recordRef=_ITEM_1),
                    scalarValue=6,
                    responseTimeMs=1234,
                ),
            ),
            experimentRef=_EXPERIMENT,
            createdAt=_NOW,
        ),
    )
    rows = list(study.judgments())
    assert rows[0].response_time_ms == 1234


def test_load_judgment_study_rejects_unknown_source() -> None:
    with pytest.raises(ValueError, match="unknown judgment source"):
        load_judgment_study(_EXPERIMENT, source="bogus")


def test_load_judgment_study_appview_not_implemented() -> None:
    with pytest.raises(NotImplementedError, match="appview"):
        load_judgment_study(_EXPERIMENT, source="appview")


def test_load_judgment_study_without_client_not_implemented() -> None:
    with pytest.raises(NotImplementedError, match="pds_client"):
        load_judgment_study(_EXPERIMENT, source="auto")


def test_exports() -> None:
    assert set(judgment_mod.__all__) == {
        "ItemDistribution",
        "JudgmentRow",
        "JudgmentStudy",
        "LabelCount",
        "Participant",
        "ParticipantSummary",
        "RegionResponseRow",
        "load_judgment_study",
    }


def _two_experiment_fake() -> tuple[_FakePds, str, str]:
    other = _EXPERIMENT.rsplit("/", 1)[0] + "/other"
    other_set = JudgmentSet(
        agent=AgentRef(id="mturk/3", name="Worker 3"),
        judgments=(_item(_ITEM_1, 50),),
        experimentRef=other,
        createdAt=_NOW,
    )
    other_def = ExperimentDef(
        name="Other", taskType="magnitude", scaleMin=0, scaleMax=100, createdAt=_NOW
    )
    fake = _study_fake()
    records = {
        _EXPERIMENT_DEF_NSID: [
            _envelope(other, other_def),
            _envelope(_EXPERIMENT, _experiment()),
        ],
        _JUDGMENT_SET_NSID: [
            _envelope(_SET_A, _set_a()),
            _envelope(_SET_A.rsplit("/", 1)[0] + "/other", other_set),
            _envelope(_SET_B, _set_b()),
        ],
        _EXPRESSION_NSID: list(fake.list_records("", _EXPRESSION_NSID)),
    }
    return _FakePds(records), _EXPERIMENT, other


def test_judgment_study_is_scoped_to_its_experiment() -> None:
    fake, demo, other = _two_experiment_fake()
    study = load_judgment_study(demo, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    assert study.experiment is not None
    assert study.experiment.name == "Demo"
    assert study.scale == (1, 7)
    assert [p.id for p in study.participants()] == ["mturk/1", "mturk/2"]
    assert len(study.judgment_sets()) == 2
    assert [d.maximum for d in study.item_distributions()] == [7, 3]
    assert study.to_arrow().num_rows == 4
    study = load_judgment_study(other, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    assert study.scale == (0, 100)
    assert [p.id for p in study.participants()] == ["mturk/3"]
    assert len(study.judgments()) == 1


def test_judgment_study_scope_accepts_a_handle_authority() -> None:
    fake, demo, _ = _two_experiment_fake()
    tail = demo.removeprefix("at://").split("/", 1)[1]
    uri = f"at://judgment.demo.example/{tail}"
    study = load_judgment_study(uri, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    assert study.scale == (1, 7)
    assert len(study.judgments()) == 4


def test_judgment_study_of_an_account_is_not_scoped() -> None:
    fake, demo, _ = _two_experiment_fake()
    account = demo.removeprefix("at://").split("/", 1)[0]
    study = load_judgment_study(f"at://{account}", source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    assert len(study.judgments()) == 5


def test_scoped_judgment_study_without_its_experiment() -> None:
    fake, demo, _ = _two_experiment_fake()
    missing = demo.rsplit("/", 1)[0] + "/missing"
    study = load_judgment_study(missing, source="pds", pds_client=fake)  # ty: ignore[invalid-argument-type]
    assert study.experiment is None
    assert study.scale == (None, None)
    assert len(study.judgments()) == 0
