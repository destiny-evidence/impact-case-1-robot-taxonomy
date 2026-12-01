import asyncio
from collections.abc import Callable
from functools import cached_property
from typing import cast
from uuid import UUID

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
from destiny_sdk.robots import RobotAutomationIn
from tenacity import AsyncRetrying, retry_if_not_exception_type, stop_after_attempt, wait_exponential

from app.extractor import InvalidDocumentError, TaxonomyExtractor
from app.util.enhancements import FailureRateThresholdExceededError, ResultHandler, find_enhancements
from app.util.runner import Runner
from app.util.util import gather_dict

NON_RETRYABLE_ERRORS = (InvalidDocumentError,)

# A reference may carry at most one live enhancement (or tombstone) from this robot before we consider the state inconsistent.
MAX_SELF_ENHANCEMENTS = 1


class ClassificationRunner(Runner):
    """
    Runner for taxonomy annotation.

    Based on IC1-inclusion wrapper to handle all cases for classification tasks listening on a parent source.

    This runner trusts that the parent runner upstream *always* writes an updated or new annotation
    when this self runner should (re-)classify a reference.
    This runner therefore explicitly does *not* check for changing abstracts directly.
    This runner will only accept exactly one parent annotation chain (incl Tombstone) and otherwise respond with an error.

    Covered cases:
         Case: has title and abstract
      1.1) Latest parent annotation is True and existing self is True      -> Apply classifier -> supersede with label
      2.1) Latest parent annotation is True and existing self is False     -> Apply classifier -> supersede with label
      3.1) Latest parent annotation is True and existing self is Tombstone -> Apply classifier -> supersede with label
      4.1) Latest parent annotation is True and no existing self exists    -> Apply classifier -> supersede with label

          Case: missing title or abstract
      1.2) Latest parent annotation is True and existing self is True      -> Supersede with Tombstone
      2.2) Latest parent annotation is True and existing self is False     -> Supersede with Tombstone
      3.2) Latest parent annotation is True and existing self is Tombstone -> Do nothing
      4.2) Latest parent annotation is True and no existing self exists    -> Do nothing

      5) Latest parent annotation is False and existing self is True      -> Supersede with Tombstone
      6) Latest parent annotation is False and existing self is False     -> Supersede with Tombstone
      7) Latest parent annotation is False and existing self is Tombstone -> Do nothing
      8) Latest parent annotation is False and no existing self exists    -> Do nothing

      9) Latest parent annotation is Tombstone and existing self is True      -> Supersede with Tombstone
     10) Latest parent annotation is Tombstone and existing self is False     -> Supersede with Tombstone
     11) Latest parent annotation is Tombstone and existing self is Tombstone -> Do nothing
     12) Latest parent annotation is Tombstone and no existing self exists    -> Do nothing

     13) Parent annotation but not high-precision                             -> Do nothing

    Cases 5-8 should have been a Tombstone upstream, so treating 9-12 the same way.
    Case 13 handled explicitly: upstream changes that touch neither our scheme/label annotation chain
    nor a Tombstone are skipped without touching the reference.

    Produces per-reference error on multiple parent annotation chains with this scheme/label combination.
    """

    def __init__(self, name: str) -> None:
        super().__init__(name=name)
        self.extractor = TaxonomyExtractor(self.settings)
        self._retrying = AsyncRetrying(
            retry=retry_if_not_exception_type(NON_RETRYABLE_ERRORS),
            stop=stop_after_attempt(self.settings.llm_num_retries + 1),
            wait=wait_exponential(multiplier=1, max=30),
            reraise=True,
        )

    def _automation_query(self) -> RobotAutomationIn:
        """Trigger whenever an enhancement from the parent robot changes on a reference."""
        return RobotAutomationIn(
            robot_id=self.settings.robot_id,
            query={
                "bool": {
                    "must": [
                        {
                            "nested": {
                                "path": "changeset.enhancements",
                                "query": {
                                    "bool": {
                                        "must": [
                                            {"term": {"changeset.enhancements.source": self.settings.upstream_robot_name}},
                                        ]
                                    }
                                },
                            }
                        }
                    ]
                },
            },
        )

    def _enhancements_to_text(self, enhancements: dict[str, list[Enhancement]]) -> tuple[str, str] | None:
        if not enhancements.get("title") or not enhancements.get("abstract"):
            return None
        title = cast("BibliographicMetadataEnhancement", enhancements["title"][-1].content).title or ""
        abstract = cast("AbstractContentEnhancement", enhancements["abstract"][-1].content).abstract
        if (len(title) + len(abstract)) < self.settings.min_text_length:
            return None
        return title, abstract

    async def _annotate_reference(self, title: str, abstract: str) -> LinkedDataEnhancement:
        """Return applied concept URIs for one reference."""
        concept_uris: list[str] = await self._retrying(self.extractor.extract, title=title, abstract=abstract)
        return LinkedDataEnhancement(
            vocabulary_uri=self.settings.vocabulary_uri,
            data={
                "@context": self.settings.context_uri,
                "@type": "LinkedDataEnhancement",
                "hasInvestigation": {
                    "@type": "Investigation",
                    "hasAppliedConcept": concept_uris,
                },
            },
        )

    async def _handle_classification(self, results: ResultHandler, needs_classification: list[tuple[UUID, dict[str, list[Enhancement]]]]) -> None:
        # 1.1.1) Latest parent annotation is True and existing self is True      -> Apply classifier -> true: supersede with label
        # 1.1.2) Latest parent annotation is True and existing self is True      -> Apply classifier -> false: supersede with label
        # 2.1.1) Latest parent annotation is True and existing self is False     -> Apply classifier -> true: supersede with label
        # 2.1.2) Latest parent annotation is True and existing self is False     -> Apply classifier -> false: supersede with label
        # 3.1.1) Latest parent annotation is True and existing self is Tombstone -> Apply classifier -> true: supersede with label
        # 3.1.2) Latest parent annotation is True and existing self is Tombstone -> Apply classifier -> false: supersede with label
        # 4.1.1) Latest parent annotation is True and no existing self exists    -> Apply classifier -> true: create enhancement
        # 4.1.2) Latest parent annotation is True and no existing self exists    -> Apply classifier -> false: create enhancement
        with self.tracer.start_as_current_span("llm.batch") as span:
            span.set_attribute("app.reference.count", len(needs_classification))
            texts = [cast("tuple[str, str]", self._enhancements_to_text(enhancements)) for _reference_id, enhancements in needs_classification]

            # One coroutine per reference, each walking the whole prompt cascade, so a slow
            # prompt only delays its own reference rather than the whole batch.
            outcomes = await asyncio.gather(
                *(self._annotate_reference(title=title, abstract=abstract) for title, abstract in texts),
                return_exceptions=True,
            )

            for (reference_id, enhancements), outcome in zip(needs_classification, outcomes, strict=True):
                if isinstance(outcome, BaseException):
                    # Report error
                    results.fail(reference_id=reference_id, reason=f"{type(outcome).__name__}: {outcome}")
                    continue

                # Submit annotations
                results.enhance(
                    reference_id=reference_id,
                    content=outcome,
                    **self._enhancement_context(enhancements),  # type: ignore[arg-type]
                )

    @cached_property
    def enhancement_filter(self) -> dict[str, Callable[[Enhancement], bool]]:
        return {
            # Include annotations by parent runner
            "parent-incl": lambda e: (
                e.source == self.settings.upstream_robot_name
                and isinstance(e.content, AnnotationEnhancement)
                and any(
                    (
                        (
                            isinstance(annotation, BooleanAnnotation)
                            and annotation.scheme == self.settings.upstream_scheme
                            and annotation.label == self.settings.upstream_label
                            and annotation.value == True  # noqa: E712
                        )
                        for annotation in e.content.annotations
                    ),
                )
            ),
            # Excluded or "tombstoned" annotations by parent runner
            "parent-excl": lambda e: (
                e.source == self.settings.upstream_robot_name
                and (
                    isinstance(e.content, TombstoneEnhancement)
                    or (
                        isinstance(e.content, AnnotationEnhancement)
                        and any(
                            (
                                (
                                    isinstance(annotation, BooleanAnnotation)
                                    and annotation.scheme == self.settings.upstream_scheme
                                    and annotation.label == self.settings.upstream_label
                                    and annotation.value == False  # noqa: E712
                                )
                                for annotation in e.content.annotations
                            ),
                        )
                    )
                )
            ),
            # This robot writes LinkedDataEnhancement (and TombstoneEnhancement) annotations.
            # Any annotation by the parent runner carrying our scheme/label, regardless of value
            "parent-anno": lambda e: (
                e.source == self.settings.upstream_robot_name
                and isinstance(e.content, AnnotationEnhancement)
                and any(
                    (
                        (
                            isinstance(annotation, BooleanAnnotation)
                            and annotation.scheme == self.settings.upstream_scheme
                            and annotation.label == self.settings.upstream_label
                        )
                        for annotation in e.content.annotations
                    ),
                )
            ),
            "self-anno": lambda e: isinstance(e.content, AnnotationEnhancement | LinkedDataEnhancement) and e.source == self.settings.self_robot_name,
            "self-tomb": lambda e: isinstance(e.content, TombstoneEnhancement) and e.source == self.settings.self_robot_name,
            "self": lambda e: e.source == self.settings.self_robot_name,
            "title": lambda e: isinstance(e.content, BibliographicMetadataEnhancement) and e.content.title is not None,
            "abstract": lambda e: isinstance(e.content, AbstractContentEnhancement) and e.content.abstract is not None,
        }

    def _handle_classification_free(self, results: ResultHandler, references: list[Reference]) -> list[tuple[UUID, dict[str, list[Enhancement]]]]:
        needs_classification: list[tuple[UUID, dict[str, list[Enhancement]]]] = []

        # First loop handles all cases that don't need classification
        for reference in references:
            try:
                existing_enhancements = gather_dict(find_enhancements(reference, self.enhancement_filter, check_reference_id=True, skip_superseded=True))
                n_parent_anno = len(existing_enhancements.get("parent-anno", []))
                n_parent_excl = len(existing_enhancements.get("parent-excl", []))
                parent_has_include = len(existing_enhancements.get("parent-incl", [])) == 1
                parent_has_exclude = n_parent_excl == 1
                self_has_anno = len(existing_enhancements.get("self-anno", [])) == 1
                self_has_tomb = len(existing_enhancements.get("self-tomb", [])) == 1
                abstract_is_valid = self._enhancements_to_text(existing_enhancements) is not None

                # 5) Latest parent annotation is False and existing self is True       -> Supersede with Tombstone
                # 6) Latest parent annotation is False and existing self is False      -> Supersede with Tombstone
                # 9) Latest parent annotation is Tombstone and existing self is True   -> Supersede with Tombstone
                # 10) Latest parent annotation is Tombstone and existing self is False -> Supersede with Tombstone
                # existing_enhancements.get("abstract") not relevant
                if not parent_has_include and parent_has_exclude and self_has_anno and not self_has_tomb:
                    results.retract(
                        reference_id=reference.id,
                        supersedes=cast("UUID", existing_enhancements["self-anno"][0].id),
                        reason="Continued upstream exclusion",
                    )

                # 7) Latest parent annotation is False and existing self is Tombstone -> Do nothing
                # 8) Latest parent annotation is False and no existing self exists    -> Do nothing
                # 11) Latest parent annotation is Tombstone and existing self is Tombstone -> Do nothing
                # 12) Latest parent annotation is Tombstone and no existing self exists    -> Do nothing
                # existing_enhancements.get("abstract") not relevant
                elif not parent_has_include and parent_has_exclude and (not self_has_anno or self_has_tomb):
                    results.skip(reference_id=reference.id, reason=None)

                #   Case: missing title or abstract
                # 1.2) Latest parent annotation is True and existing self is True      -> Supersede with Tombstone
                # 2.2) Latest parent annotation is True and existing self is False     -> Supersede with Tombstone
                elif parent_has_include and not parent_has_exclude and self_has_anno and not self_has_tomb and not abstract_is_valid:
                    results.retract(
                        reference_id=reference.id,
                        supersedes=cast("UUID", existing_enhancements["self-anno"][0].id),
                        reason="Missing title or abstract",
                    )

                #   Case: missing title or abstract
                # 3.2) Latest parent annotation is True and existing self is Tombstone -> do nothing
                # 4.2) Latest parent annotation is True and no existing self exists    -> do nothing
                elif parent_has_include and not parent_has_exclude and (not self_has_anno or self_has_tomb) and not abstract_is_valid:
                    results.skip(reference_id=reference.id, reason=None)

                #  Case: has title AND abstract
                # 1.1) Latest parent annotation is True and existing self is True      -> Apply classifier -> supersede with (true: label, false: Tombstone)
                # 2.1) Latest parent annotation is True and existing self is False     -> Apply classifier -> supersede with (true: label, false: Tombstone)
                # 3.1) Latest parent annotation is True and existing self is Tombstone -> Apply classifier -> true: supersede with label, false: do nothing
                # 4.1) Latest parent annotation is True and no existing self exists    -> Apply classifier -> true: create enhancement, false: do nothing
                elif (
                    parent_has_include
                    and not parent_has_exclude
                    and abstract_is_valid
                    and len(existing_enhancements.get("self", [])) <= MAX_SELF_ENHANCEMENTS  # has one or none self enhancement (tombstone or annotation)
                ):
                    needs_classification.append((reference.id, existing_enhancements))

                # 13) Parent annotation but not with our scheme/label, or an unrelated upstream change -> Do nothing
                elif not parent_has_include and not parent_has_exclude and n_parent_anno == 0 and n_parent_excl == 0:
                    results.skip(reference_id=reference.id, reason="Upstream change does not concern this robot")

                # Inconsistent data, e.g. multiple parent annotation chains with our scheme/label -> Error!
                else:
                    results.fail(reference_id=reference.id, reason="Undefined constellation of prior enhancements!")

            # except FailureRateThresholdExceededError:
            #     # Exceeded max failure rate, stop right away!
            #     raise
            except Exception as e:  # noqa: BLE001
                results.fail(reference_id=reference.id, reason=f"Failed to process reference: {e}")
        return needs_classification

    @classmethod
    def _enhancement_context(cls, enhancements: dict[str, list[Enhancement]]) -> dict[str, list[UUID] | UUID | None]:
        return {
            "derived_from": [
                # We derive only from what the decision was based on (title, abstract), not from what prompted it (the parent-incl annotation).
                cast("UUID", enhancements["title"][-1].id),
                cast("UUID", enhancements["abstract"][-1].id),
            ],
            "supersedes": enhancements["self"][-1].id if enhancements.get("self") else None,
        }

    async def _loop_task(self) -> bool:
        """Task for single loop of the enhancement runner."""
        # Poll for approved requests for enhancements
        batch_info, references = await self.repository.get_next_batch()

        if batch_info is None or references is None:
            self.loop_logger.debug("No batches available")
            return False

        # Set up result handler
        results = ResultHandler(
            robot_name=self.settings.self_robot_name,
            robot_version=self.settings.robot_version,
            enhancement_visibility=self.settings.enhancement_visibility,
            max_batch_failure_rate=self.settings.max_failure_rate,
            n_total=len(references),
            check_unique_reference_id=True,
            logger=self.loop_logger.getChild("results"),
        )

        # Process simple cases that do not require classification
        try:
            needs_classification = self._handle_classification_free(results=results, references=references)
            # Run remaining references through classifier
            if len(needs_classification) > 0:
                await self._handle_classification(results=results, needs_classification=needs_classification)
        except FailureRateThresholdExceededError as e:
            # Systemic outage: leave the batch unfinalised for redelivery and shut the robot down.
            self.loop_logger.error(f"Abandoning batch {batch_info.id} for redelivery: {e}")
            await self.stop()
            return False

        # Submit to repository
        enhancements = results.prepare_response()
        await self.repository.submit_enhancements(
            batch_info=batch_info,
            enhancements=enhancements,
        )

        self.loop_logger.info(f"Submitted {len(enhancements):,} enhancements.")
        return True
