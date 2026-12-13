"""Database layer: dedupe, state transitions, answer conflicts, stats."""

from __future__ import annotations

import pytest

from core.errors import InvalidStateTransition
from core.states import AppState
from database.database import Database, make_dedupe_key, normalize_question
from database.models import Job, MatchBreakdown


class TestDeduplication:
    def test_same_job_from_two_sources_is_one_row(self, db: Database) -> None:
        first, created_1 = db.upsert_job(Job(
            company="Globex", title="AI Engineer Intern",
            url="https://boards.greenhouse.io/globex/jobs/4001?utm_source=linkedin",
            source="linkedin", external_job_id="4001",
        ))
        second, created_2 = db.upsert_job(Job(
            company="Globex", title="AI Engineer Intern",
            url="https://boards.greenhouse.io/globex/jobs/4001?gh_src=abc",
            source="greenhouse", external_job_id="4001",
        ))
        assert created_1 is True
        assert created_2 is False
        assert first.id == second.id

    def test_tracking_params_do_not_defeat_dedupe(self) -> None:
        a = make_dedupe_key("Globex", "AI Engineer", "https://x.com/jobs/1?utm=a")
        b = make_dedupe_key("Globex", "AI Engineer", "https://x.com/jobs/1?utm=b")
        assert a == b

    def test_different_roles_at_same_company_are_distinct(self, db: Database) -> None:
        db.upsert_job(Job(company="Globex", title="AI Engineer", url="https://x/1", source="s"))
        _, created = db.upsert_job(
            Job(company="Globex", title="Data Scientist", url="https://x/2", source="s")
        )
        assert created is True

    def test_reupsert_fills_in_a_missing_description(self, db: Database) -> None:
        db.upsert_job(Job(company="Globex", title="AI Engineer",
                          url="https://x/1", source="linkedin", external_job_id="9"))
        job, _ = db.upsert_job(Job(company="Globex", title="AI Engineer",
                                   url="https://x/1", source="greenhouse",
                                   external_job_id="9", description="Full text here"))
        assert job.description == "Full text here"


class TestApplicationLifecycle:
    def test_one_application_per_job(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        first = db.create_application(job.id)
        second = db.create_application(job.id)
        assert first.id == second.id

    def test_legal_transitions_are_recorded(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        app = db.create_application(job.id)
        for state in (AppState.ANALYZING, AppState.QUALIFIED, AppState.READY, AppState.APPLYING):
            app = db.transition_application(app.id, state)
        assert app.status == AppState.APPLYING.value
        assert app.previous_status == AppState.READY.value
        assert app.started_at is not None

    def test_illegal_transition_is_refused(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        app = db.create_application(job.id)
        with pytest.raises(InvalidStateTransition):
            db.transition_application(app.id, AppState.SUBMITTED)

    def test_terminal_state_cannot_be_left(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        app = db.create_application(job.id)
        for state in (AppState.ANALYZING, AppState.QUALIFIED, AppState.READY,
                      AppState.APPLYING, AppState.READY_FOR_APPROVAL,
                      AppState.SUBMITTING, AppState.SUBMITTED):
            app = db.transition_application(app.id, state)
        with pytest.raises(InvalidStateTransition):
            db.transition_application(app.id, AppState.APPLYING)

    def test_force_bypasses_validation_for_recovery(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        app = db.create_application(job.id)
        app = db.transition_application(app.id, AppState.NEEDS_HUMAN_REVIEW, force=True)
        assert app.status == AppState.NEEDS_HUMAN_REVIEW.value

    def test_submitted_at_is_stamped(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        app = db.create_application(job.id)
        for state in (AppState.ANALYZING, AppState.QUALIFIED, AppState.READY,
                      AppState.APPLYING, AppState.READY_FOR_APPROVAL,
                      AppState.SUBMITTING, AppState.SUBMITTED):
            app = db.transition_application(app.id, state)
        assert app.submitted_at is not None
        assert db.applications_submitted_today() == 1


class TestCandidateAnswers:
    def test_equivalent_phrasings_normalize_together(self) -> None:
        variants = [
            "Are you authorized to work in the U.S.?",
            "Are you legally authorized to work in the US?",
            "Are you authorized to work in the United States?",
        ]
        normalized = {normalize_question(v) for v in variants}
        assert len(normalized) == 1

    def test_conflicting_answer_is_refused(self, db: Database) -> None:
        db.add_candidate_answer("Expected graduation date?", "2027-05")
        with pytest.raises(ValueError, match="Conflicting"):
            db.add_candidate_answer("Expected graduation date?", "2028-05")

    def test_conflict_can_be_overridden_explicitly(self, db: Database) -> None:
        db.add_candidate_answer("Expected graduation date?", "2027-05")
        updated = db.add_candidate_answer(
            "Expected graduation date?", "2028-05", allow_conflict=True
        )
        assert updated.answer == "2028-05"

    def test_identical_answer_is_idempotent(self, db: Database) -> None:
        first = db.add_candidate_answer("Are you 18 or older?", "Yes")
        second = db.add_candidate_answer("Are you 18 or older?", "Yes")
        assert first.id == second.id
        assert len(db.list_candidate_answers()) == 1


class TestHumanRequests:
    def test_uids_are_sequential_and_unique(self, db: Database) -> None:
        uids = [db.create_human_request(f"Q{i}?").request_uid for i in range(3)]
        assert len(set(uids)) == 3
        assert all(u.startswith("Q-") for u in uids)

    def test_answering_moves_it_out_of_pending(self, db: Database) -> None:
        request = db.create_human_request("Do you need sponsorship?")
        assert len(db.pending_human_requests()) == 1
        db.answer_human_request(request.request_uid, "Yes")
        assert len(db.pending_human_requests()) == 0
        assert db.get_human_request(request.request_uid).answer == "Yes"

    def test_answering_twice_does_not_overwrite(self, db: Database) -> None:
        request = db.create_human_request("Q?")
        db.answer_human_request(request.request_uid, "First")
        db.answer_human_request(request.request_uid, "Second")
        assert db.get_human_request(request.request_uid).answer == "First"


class TestScoresAndStats:
    def test_score_is_saved_and_mirrored_onto_the_job(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        db.save_score(job.id, MatchBreakdown(
            total=88.5, dimensions={"technical_skills": 90.0},
            label="VERY_STRONG", hard_fails=[], unknowns=["salary"],
        ))
        assert db.get_score(job.id).match_score == 88.5
        assert db.get_job(job.id).match_score == 88.5
        assert db.get_score(job.id).unknown_list == ["salary"]

    def test_saving_a_score_twice_updates_in_place(self, db: Database) -> None:
        job, _ = db.upsert_job(Job(company="A", title="B", url="https://x/1", source="s"))
        db.save_score(job.id, MatchBreakdown(total=70.0, dimensions={}))
        db.save_score(job.id, MatchBreakdown(total=90.0, dimensions={}))
        assert db.get_score(job.id).match_score == 90.0

    def test_stats_counts_are_coherent(self, db: Database) -> None:
        for i in range(3):
            job, _ = db.upsert_job(
                Job(company=f"C{i}", title="AI Engineer", url=f"https://x/{i}", source="s")
            )
            db.save_score(job.id, MatchBreakdown(total=80.0 + i, dimensions={}))
        stats = db.stats()
        assert stats["jobs_discovered"] == 3
        assert stats["jobs_analyzed"] == 3
        assert stats["top_score"] == 82.0


class TestRuntimeState:
    def test_state_roundtrips_json(self, db: Database) -> None:
        db.set_state("paused", True)
        db.set_state("schedule", {"morning": "08:00"})
        assert db.get_state("paused") is True
        assert db.get_state("schedule")["morning"] == "08:00"
        assert db.get_state("missing", "fallback") == "fallback"
