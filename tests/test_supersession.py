"""
Routing and supersession behaviour of `ClassificationRunner._loop_task`.

Covers the cases documented on `ClassificationRunner`:
  - upstream exclusion/tombstone + live self enhancement -> tombstone superseding the self enhancement
  - upstream exclusion/tombstone + no live self enhancement -> do nothing
  - upstream inclusion + missing text + live self enhancement -> tombstone
  - upstream inclusion + valid text -> classify and write an LDE that supersedes the live self enhancement
  - upstream change unrelated to our scheme/label (case 13) -> do nothing
  - multiple parent annotation chains / duplicate live self enhancements -> per-reference error

Plus batch handling: empty batches, mixed batches, classification errors, and the
failure-rate threshold that abandons the batch for redelivery and stops the runner.
"""

import asyncio
from collections.abc import Callable, Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from uuid import UUID, uuid4

import pytest
from destiny_sdk.enhancements import (
    AbstractContentEnhancement,
    AnnotationEnhancement,
    BibliographicMetadataEnhancement,
    BooleanAnnotation,
    Enhancement,
    LinkedDataEnhancement,
    TombstoneEnhancement,
)
from destiny_sdk.references import Reference
from destiny_sdk.robots import EnhancementResultEntry, LinkedRobotError, RobotEnhancementBatch
from destiny_sdk.visibility import Visibility

from app.robots.robot_taxonomy import ClassificationRunner

if TYPE_CHECKING:
    from pydantic import HttpUrl

    from app.util.repository import Repository

# Pinned on each test robot's settings copy, so fake data and robot agree regardless of defaults.
SELF_ROBOT = "taxonomy-test-robot"
UPSTREAM_ROBOT = "inclusion-test-robot"
UPSTREAM_SCHEME = "domain-inclusion"
UPSTREAM_LABEL = "destiny-high-precision"

VOCAB_URI = "https://vocab.example.org/v1"
CONTEXT_URI = "https://vocab.example.org/context.jsonld"

# Comfortably above the default `min_text_length` of 200 characters.
LONG_ABSTRACT = "Abstract sentence describing the study. " * 10


# --------------------------------------------------------------------------- fake data builders


def _make_reference(enhancements: Sequence[Enhancement] | None = None) -> Reference:
    return Reference(id=uuid4(), enhancements=list(enhancements) if enhancements is not None else None)


def _make_lde(reference_id: UUID, *, supersedes: UUID | None = None, source: str = SELF_ROBOT) -> Enhancement:
    return Enhancement(
        id=uuid4(),
        reference_id=reference_id,
        source=source,
        visibility=Visibility.PUBLIC,
        supersedes=supersedes,
        content=LinkedDataEnhancement(vocabulary_uri=cast("HttpUrl", VOCAB_URI), data={"@context": CONTEXT_URI, "seed": "existing"}),
    )


def _make_inclusion(
    reference_id: UUID,
    *,
    value: bool,
    supersedes: UUID | None = None,
    scheme: str = UPSTREAM_SCHEME,
    label: str = UPSTREAM_LABEL,
) -> Enhancement:
    return Enhancement(
        id=uuid4(),
        reference_id=reference_id,
        source=UPSTREAM_ROBOT,
        visibility=Visibility.PUBLIC,
        supersedes=supersedes,
        content=AnnotationEnhancement(annotations=[BooleanAnnotation(scheme=scheme, label=label, value=value)]),
    )


def _make_parent_tombstone(reference_id: UUID, *, supersedes: UUID | None = None) -> Enhancement:
    return Enhancement(
        id=uuid4(),
        reference_id=reference_id,
        source=UPSTREAM_ROBOT,
        visibility=Visibility.PUBLIC,
        supersedes=supersedes,
        content=TombstoneEnhancement(reason="withdrawn upstream in test data"),
    )


def _make_self_tombstone(reference_id: UUID, *, supersedes: UUID) -> Enhancement:
    return Enhancement(
        id=uuid4(),
        reference_id=reference_id,
        source=SELF_ROBOT,
        visibility=Visibility.PUBLIC,
        supersedes=supersedes,
        content=TombstoneEnhancement(reason="withdrawn in test data"),
    )


def _make_title(reference_id: UUID, title: str) -> Enhancement:
    return Enhancement(
        id=uuid4(),
        reference_id=reference_id,
        source="extraction-robot",
        visibility=Visibility.PUBLIC,
        content=BibliographicMetadataEnhancement(title=title),
    )


def _make_abstract(reference_id: UUID, abstract: str = LONG_ABSTRACT) -> Enhancement:
    return Enhancement(
        id=uuid4(),
        reference_id=reference_id,
        source="extraction-robot",
        visibility=Visibility.PUBLIC,
        content=AbstractContentEnhancement(abstract=abstract, process="other"),
    )


def _make_classifiable(reference: Reference, *, title: str, with_text: bool = True) -> list[Enhancement]:
    """Inclusion=True plus title and abstract enhancements, i.e. a reference that should get classified."""
    enhancements: list[Enhancement] = [_make_inclusion(reference.id, value=True)]
    if with_text:
        enhancements += [_make_title(reference.id, title), _make_abstract(reference.id)]
    return enhancements


# --------------------------------------------------------------------------- test doubles


class _FakeRepository:
    """Stands in for `Repository`: serves one prepared batch and captures submissions."""

    def __init__(self, references: list[Reference], *, empty_batch_info: bool = False) -> None:
        self.batch = RobotEnhancementBatch(
            id=uuid4(),
            reference_storage_url=cast("HttpUrl", "https://example.test/refs.jsonl"),
            result_storage_url=cast("HttpUrl", "https://example.test/results.jsonl"),
        )
        self.references = references
        # Simulates the repository handing back a batch lease but no references at all.
        self._empty_batch_info = empty_batch_info
        self.submitted: list[EnhancementResultEntry] | None = None
        self.submit_calls = 0

    async def get_next_batch(self) -> tuple[RobotEnhancementBatch | None, list[Reference] | None]:
        if self._empty_batch_info:
            return None, None
        return self.batch, self.references

    async def submit_enhancements(self, batch_info: RobotEnhancementBatch, enhancements: Sequence[EnhancementResultEntry]) -> None:
        assert batch_info is self.batch
        self.submit_calls += 1
        self.submitted = list(enhancements)


class _FakeClassifier:
    """Stands in for `ClassificationRunner._annotate_reference`: records calls, returns canned concepts."""

    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.classified: list[str] = []

    async def __call__(self, *, title: str, abstract: str) -> LinkedDataEnhancement:
        if self.error is not None:
            raise self.error
        self.classified.append(title)
        return LinkedDataEnhancement(
            vocabulary_uri=cast("HttpUrl", VOCAB_URI),
            data={
                "@context": CONTEXT_URI,
                "@type": "LinkedDataEnhancement",
                "hasInvestigation": {
                    "@type": "Investigation",
                    "hasAppliedConcept": [f"{VOCAB_URI}/concept/{title}"],
                },
            },
        )


# --------------------------------------------------------------------------- harness


RobotFactory = Callable[..., tuple[ClassificationRunner, _FakeRepository, _FakeClassifier]]


@pytest.fixture
def make_robot(monkeypatch: pytest.MonkeyPatch) -> RobotFactory:
    def make(
        references: list[Reference],
        *,
        max_failure_rate: float | None = None,
        classifier_error: Exception | None = None,
        empty_batch_info: bool = False,
    ) -> tuple[ClassificationRunner, _FakeRepository, _FakeClassifier]:
        # Keep the real LLM extractor out of the loop; the fake classifier replaces _annotate_reference below.
        monkeypatch.setattr("app.robots.robot_taxonomy.TaxonomyExtractor", lambda _settings: SimpleNamespace())

        robot = ClassificationRunner(name="taxonomy")
        # get_settings() is cached and shared, so mutate a copy instead of the global instance.
        robot.settings = robot.settings.model_copy(
            update={
                "self_robot_name": SELF_ROBOT,
                "upstream_robot_name": UPSTREAM_ROBOT,
                "upstream_scheme": UPSTREAM_SCHEME,
                "upstream_label": UPSTREAM_LABEL,
                "max_failure_rate": max_failure_rate,
            },
        )

        repository = _FakeRepository(references, empty_batch_info=empty_batch_info)
        robot.repository = cast("Repository", repository)

        classifier = _FakeClassifier(error=classifier_error)
        setattr(robot, "_annotate_reference", classifier)  # noqa: B010

        return robot, repository, classifier

    return make


def _submitted_enhancements(repository: _FakeRepository) -> list[Enhancement]:
    assert repository.submitted is not None, "robot never submitted"
    return [entry for entry in repository.submitted if isinstance(entry, Enhancement)]


def _submitted_errors(repository: _FakeRepository) -> list[LinkedRobotError]:
    assert repository.submitted is not None, "robot never submitted"
    return [entry for entry in repository.submitted if isinstance(entry, LinkedRobotError)]


def _concepts_of(enhancement: Enhancement) -> list[str]:
    assert isinstance(enhancement.content, LinkedDataEnhancement)
    investigation = enhancement.content.data["hasInvestigation"]
    assert isinstance(investigation, dict)
    applied = investigation["hasAppliedConcept"]
    assert isinstance(applied, list)
    return [str(uri) for uri in applied]


def _run_loop_assert_batch_processed(robot: ClassificationRunner) -> None:
    """Run one loop iteration and assert a batch was processed."""
    assert asyncio.run(robot._loop_task()) is True  # noqa: SLF001


# --------------------------------------------------------------------------- upstream exclusion


class TestUpstreamExclusion:
    """Cases 5-12: the latest parent annotation is False or a Tombstone."""

    def test_excluded_with_live_self_lde_writes_superseding_tombstone(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        taxonomy_enh = _make_lde(reference.id)
        reference.enhancements = [_make_inclusion(reference.id, value=False), taxonomy_enh]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        assert _submitted_errors(repository) == []
        (tombstone,) = _submitted_enhancements(repository)
        assert isinstance(tombstone.content, TombstoneEnhancement)
        assert tombstone.supersedes == taxonomy_enh.id
        assert tombstone.reference_id == reference.id
        assert tombstone.source == SELF_ROBOT
        assert tombstone.visibility == Visibility.PUBLIC

    @pytest.mark.parametrize("cascade_stopped_early", [False, True])
    def test_no_visible_upstream_inclusion_retracts_self_lde(self, make_robot: RobotFactory, cascade_stopped_early: bool) -> None:
        """The repository hides tombstoned chains from robots, and a cascade that stopped early has no high-precision label."""
        reference = _make_reference()
        taxonomy_enh = _make_lde(reference.id)
        upstream = [_make_inclusion(reference.id, value=False, label="destiny-high-recall")] if cascade_stopped_early else []
        reference.enhancements = [*upstream, taxonomy_enh]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        assert _submitted_errors(repository) == []
        (tombstone,) = _submitted_enhancements(repository)
        assert isinstance(tombstone.content, TombstoneEnhancement)
        assert tombstone.supersedes == taxonomy_enh.id

    def test_upstream_tombstone_treated_like_exclusion(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        taxonomy_enh = _make_lde(reference.id)
        reference.enhancements = [_make_parent_tombstone(reference.id), taxonomy_enh]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        (tombstone,) = _submitted_enhancements(repository)
        assert isinstance(tombstone.content, TombstoneEnhancement)
        assert tombstone.supersedes == taxonomy_enh.id

    def test_excluded_with_already_tombstoned_self_does_nothing(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        taxonomy_enh = _make_lde(reference.id)
        reference.enhancements = [
            _make_inclusion(reference.id, value=False),
            taxonomy_enh,
            _make_self_tombstone(reference.id, supersedes=taxonomy_enh.id),
        ]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert _submitted_enhancements(repository) == []
        assert _submitted_errors(repository) == []
        assert classifier.classified == []

    def test_excluded_without_self_enhancement_does_nothing(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        reference.enhancements = [_make_inclusion(reference.id, value=False)]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert _submitted_enhancements(repository) == []
        assert _submitted_errors(repository) == []
        assert classifier.classified == []


# --------------------------------------------------------------------------- inclusion, missing text


class TestInclusionMissingText:
    """Cases 1.2-4.2: latest parent annotation is True but title or abstract is missing or too short."""

    def test_missing_abstract_supersedes_self_lde_with_tombstone(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        taxonomy_enh = _make_lde(reference.id)
        reference.enhancements = [_make_inclusion(reference.id, value=True), taxonomy_enh, _make_title(reference.id, "Only a title")]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        (tombstone,) = _submitted_enhancements(repository)
        assert isinstance(tombstone.content, TombstoneEnhancement)
        assert tombstone.supersedes == taxonomy_enh.id

    def test_missing_abstract_without_self_enhancement_does_nothing(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        reference.enhancements = [_make_inclusion(reference.id, value=True), _make_title(reference.id, "Only a title")]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert _submitted_enhancements(repository) == []
        assert _submitted_errors(repository) == []
        assert classifier.classified == []

    def test_too_short_text_not_classified(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        reference.enhancements = [
            *_make_classifiable(reference, title="t", with_text=False),
            _make_title(reference.id, "t"),
            _make_abstract(reference.id, abstract="too short"),
        ]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        assert _submitted_enhancements(repository) == []
        assert _submitted_errors(repository) == []


# --------------------------------------------------------------------------- inclusion, classified


class TestClassificationSupersession:
    """Cases 1.1-4.1: latest parent annotation is True, text is valid -> classify and supersede the chain head."""

    def test_included_no_self_writes_new_lde_without_supersession(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title, abstract = "Climate adaptation study", LONG_ABSTRACT
        title_enh = _make_title(reference.id, title)
        abstract_enh = _make_abstract(reference.id, abstract)
        reference.enhancements = [_make_inclusion(reference.id, value=True), title_enh, abstract_enh]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == [title]
        (lde,) = _submitted_enhancements(repository)
        assert isinstance(lde.content, LinkedDataEnhancement)
        assert lde.supersedes is None
        assert lde.reference_id == reference.id
        assert lde.source == SELF_ROBOT
        assert _concepts_of(lde) == [f"{VOCAB_URI}/concept/{title}"]
        # Derived from what the decision was based on (title + abstract), not the prompting parent annotation.
        assert lde.derived_from is not None
        assert set(lde.derived_from) == {title_enh.id, abstract_enh.id}

    def test_classifies_on_first_title_and_abstract(self, make_robot: RobotFactory) -> None:
        """The repository orders enhancements highest priority first, so the first title and abstract are the ones to use."""
        reference = _make_reference()
        title_enh, other_title_enh = _make_title(reference.id, "Preferred title"), _make_title(reference.id, "Fallback title")
        abstract_enh, other_abstract_enh = _make_abstract(reference.id), _make_abstract(reference.id)
        reference.enhancements = [_make_inclusion(reference.id, value=True), title_enh, abstract_enh, other_title_enh, other_abstract_enh]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == ["Preferred title"]
        (lde,) = _submitted_enhancements(repository)
        assert lde.derived_from is not None
        assert set(lde.derived_from) == {title_enh.id, abstract_enh.id}

    def test_included_with_live_self_lde_supersedes_it(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title = "Existing taxonomy entry"
        taxonomy_enh = _make_lde(reference.id)
        reference.enhancements = [_make_inclusion(reference.id, value=True), _make_title(reference.id, title), _make_abstract(reference.id), taxonomy_enh]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == [title]
        (lde,) = _submitted_enhancements(repository)
        assert isinstance(lde.content, LinkedDataEnhancement)
        assert lde.supersedes == taxonomy_enh.id

    def test_supersedes_the_chain_head_not_a_superseded_ancestor(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title = "Chain head test"
        first = _make_lde(reference.id)
        head = _make_lde(reference.id, supersedes=first.id)
        reference.enhancements = [_make_inclusion(reference.id, value=True), _make_title(reference.id, title), _make_abstract(reference.id), first, head]

        robot, repository, _classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        (lde,) = _submitted_enhancements(repository)
        assert lde.supersedes == head.id  # the superseded `first` must not be targeted twice

    def test_self_tombstone_head_continues_the_chain(self, make_robot: RobotFactory) -> None:
        """Case 3.1: live self is a Tombstone -> the new LDE supersedes the Tombstone (docstring: supersede with label)."""
        reference = _make_reference()
        title = "Revived chain test"
        withdrawn = _make_lde(reference.id)
        tomb = _make_self_tombstone(reference.id, supersedes=withdrawn.id)
        reference.enhancements = [_make_inclusion(reference.id, value=True), _make_title(reference.id, title), _make_abstract(reference.id), withdrawn, tomb]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == [title]
        (lde,) = _submitted_enhancements(repository)
        assert isinstance(lde.content, LinkedDataEnhancement)
        assert lde.supersedes == tomb.id

    def test_duplicate_live_self_enhancements_error(self, make_robot: RobotFactory) -> None:
        """Two competing live self enhancements (inconsistent ODS state) -> per-reference error, no classification."""
        reference = _make_reference()
        title = "Duplicate live LDEs"
        first, second = _make_lde(reference.id), _make_lde(reference.id)
        reference.enhancements = [_make_inclusion(reference.id, value=True), _make_title(reference.id, title), _make_abstract(reference.id), first, second]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        assert _submitted_enhancements(repository) == []
        (error,) = _submitted_errors(repository)
        assert error.reference_id == reference.id

    def test_foreign_lde_does_not_count_as_existing_taxonomy(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title = "Foreign LDE test"
        foreign_lde = _make_lde(reference.id, source="some-other-robot")
        reference.enhancements = [_make_inclusion(reference.id, value=True), _make_title(reference.id, title), _make_abstract(reference.id), foreign_lde]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == [title]
        (lde,) = _submitted_enhancements(repository)
        assert lde.supersedes is None  # new chain, foreign enhancement untouched

    def test_enhancements_for_a_different_reference_are_ignored(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title = "Foreign reference test"
        foreign_reference_enh = _make_lde(uuid4())  # same source, but attached to another reference
        reference.enhancements = [
            _make_inclusion(reference.id, value=True),
            _make_title(reference.id, title),
            _make_abstract(reference.id),
            foreign_reference_enh,
        ]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == [title]
        (lde,) = _submitted_enhancements(repository)
        assert lde.supersedes is None

    def test_superseded_exclusion_annotation_no_longer_excludes(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title = "Flipped decision test"
        old_exclusion = _make_inclusion(reference.id, value=False)
        reference.enhancements = [
            old_exclusion,
            _make_inclusion(reference.id, value=True, supersedes=old_exclusion.id),
            _make_title(reference.id, title),
            _make_abstract(reference.id),
        ]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == [title]
        (lde,) = _submitted_enhancements(repository)
        assert lde.supersedes is None


# --------------------------------------------------------------------------- case 13 and inconsistent state


class TestUnrelatedAndInconsistentState:
    """Case 13 (skip) and genuinely inconsistent enhancement states (per-reference error)."""

    @pytest.mark.parametrize(
        ("value", "scheme", "label"),
        [
            pytest.param(True, "other-scheme", UPSTREAM_LABEL, id="true-other-scheme"),
            pytest.param(False, "other-scheme", UPSTREAM_LABEL, id="false-other-scheme"),
            pytest.param(True, UPSTREAM_SCHEME, "other-label", id="true-other-label"),
        ],
    )
    def test_upstream_annotation_with_other_scheme_or_label_is_skipped(
        self,
        make_robot: RobotFactory,
        value: bool,
        scheme: str,
        label: str,
    ) -> None:
        """Case 13: the upstream change does not concern this robot's scheme/label -> do nothing, not an error."""
        reference = _make_reference()
        reference.enhancements = [_make_inclusion(reference.id, value=value, scheme=scheme, label=label)]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert _submitted_enhancements(repository) == []
        assert _submitted_errors(repository) == []
        assert classifier.classified == []

    def test_multiple_live_parent_inclusions_error(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title = "Two parent chains"
        reference.enhancements = [
            _make_inclusion(reference.id, value=True),
            _make_inclusion(reference.id, value=True),
            _make_title(reference.id, title),
            _make_abstract(reference.id),
        ]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        assert _submitted_enhancements(repository) == []
        (error,) = _submitted_errors(repository)
        assert error.reference_id == reference.id

    def test_conflicting_live_inclusion_and_exclusion_error(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        title = "Contradicting parent state"
        reference.enhancements = [
            _make_inclusion(reference.id, value=True),
            _make_inclusion(reference.id, value=False),
            _make_title(reference.id, title),
            _make_abstract(reference.id),
        ]

        robot, repository, classifier = make_robot([reference])

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        assert _submitted_enhancements(repository) == []
        (error,) = _submitted_errors(repository)
        assert error.reference_id == reference.id


# --------------------------------------------------------------------------- batch handling


class TestBatchHandling:
    """Routing across a mixed batch, error reporting, threshold shutdown, and empty-batch short circuits."""

    def test_mixed_batch_routes_each_reference_to_the_right_case(self, make_robot: RobotFactory) -> None:
        excluded_retired = _make_reference()
        old_taxonomy = _make_lde(excluded_retired.id)
        excluded_retired.enhancements = [_make_inclusion(excluded_retired.id, value=False), old_taxonomy]

        unrelated = _make_reference()
        unrelated.enhancements = [_make_inclusion(unrelated.id, value=True, scheme="other-scheme")]

        fresh = _make_reference()
        fresh_title = "Fresh reference"
        fresh.enhancements = [_make_inclusion(fresh.id, value=True), _make_title(fresh.id, fresh_title), _make_abstract(fresh.id)]

        taxonomised = _make_reference()
        live_title = "Taxonomised reference"
        live_taxonomy = _make_lde(taxonomised.id)
        taxonomised.enhancements = [
            _make_inclusion(taxonomised.id, value=True),
            _make_title(taxonomised.id, live_title),
            _make_abstract(taxonomised.id),
            live_taxonomy,
        ]

        robot, repository, classifier = make_robot([excluded_retired, unrelated, fresh, taxonomised])

        _run_loop_assert_batch_processed(robot)
        assert sorted(classifier.classified) == sorted([fresh_title, live_title])

        enhancements = _submitted_enhancements(repository)
        assert len(enhancements) == 3

        tombstones = [e for e in enhancements if isinstance(e.content, TombstoneEnhancement)]
        new_lde = [e for e in enhancements if e.reference_id == fresh.id]
        superseded_lde = [e for e in enhancements if e.reference_id == taxonomised.id]

        assert len(tombstones) == 1
        assert tombstones[0].supersedes == old_taxonomy.id
        assert len(new_lde) == 1
        assert new_lde[0].supersedes is None
        assert len(superseded_lde) == 1
        assert superseded_lde[0].supersedes == live_taxonomy.id
        assert _submitted_errors(repository) == []

    def test_classification_error_reported_per_reference(self, make_robot: RobotFactory) -> None:
        reference = _make_reference()
        reference.enhancements = _make_classifiable(reference, title="Doomed classification")

        robot, repository, classifier = make_robot([reference], classifier_error=RuntimeError("endpoint down"))

        _run_loop_assert_batch_processed(robot)
        assert classifier.classified == []
        assert _submitted_enhancements(repository) == []
        (error,) = _submitted_errors(repository)
        assert error.reference_id == reference.id
        assert "RuntimeError" in error.message

    def test_failure_rate_threshold_abandons_batch_and_stops_runner(self, make_robot: RobotFactory) -> None:
        first, second = _make_reference(), _make_reference()
        first.enhancements = _make_classifiable(first, title="First doomed")
        second.enhancements = _make_classifiable(second, title="Second doomed")

        robot, repository, _classifier = make_robot([first, second], max_failure_rate=0.5, classifier_error=RuntimeError("endpoint down"))

        assert asyncio.run(robot._loop_task()) is False  # noqa: SLF001
        # The batch is left unfinalised for redelivery...
        assert repository.submitted is None
        assert repository.submit_calls == 0
        # ... and the runner shuts down instead of spinning on the same batch.
        assert robot.shutdown_event.is_set()

    def test_no_batch_returns_false_without_submitting(self, make_robot: RobotFactory) -> None:
        robot, repository, classifier = make_robot([], empty_batch_info=True)

        assert asyncio.run(robot._loop_task()) is False  # noqa: SLF001
        assert repository.submitted is None
        assert repository.submit_calls == 0
        assert classifier.classified == []

    def test_batch_with_no_references_finalises_without_enhancements(self, make_robot: RobotFactory) -> None:
        """The batch lease was handed out and processed (trivially): finalise it with an empty result set."""
        robot, repository, classifier = make_robot([])

        _run_loop_assert_batch_processed(robot)
        assert repository.submitted == []
        assert repository.submit_calls == 1
        assert classifier.classified == []
