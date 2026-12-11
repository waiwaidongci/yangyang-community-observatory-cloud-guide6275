"""Wire each guide's actions through the same transactional operator interface."""
from . import audiences, decisions, desk, index, lecture, releases


def configure(db):
    releases.configure(db)
    audiences.configure(db)
    index.configure(db)
    desk.configure(db)
    lecture.configure(db)


def stage(db, data):
    return releases.stage(db, data, decisions.validate, index.write)


# Lecture-handout operations.  The canonical names follow the service's
# verb-phrase kebab-case convention; the extra aliases keep the same
# operation reachable under the domain vocabulary used by operators and
# callers (session script / issue copy / replan analysis).
LECTURE_ACTIONS = {
    # Batch compilation and pre-flight balance checks.
    "preview-lecture-batch": lecture.preview,
    "plan-lecture-batch": lecture.preview,
    "check-lecture-batch": lecture.preview,
    "validate-lecture-batch": lecture.preview,
    "create-lecture-batch": lecture.create_batch,
    "stage-lecture-batch": lecture.create_batch,
    "register-lecture-batch": lecture.create_batch,
    "open-lecture-batch": lecture.create_batch,
    "start-lecture-batch": lecture.create_batch,
    "new-lecture-batch": lecture.create_batch,
    "submit-lecture-batch": lecture.create_batch,
    "compile-lecture-batch": lecture.create_batch,
    "create-lecture-handout-batch": lecture.create_batch,
    "build-lecture-handouts": lecture.create_batch,
    "list-lecture-batches": lecture.list_batches,
    "show-lecture-batch": lecture.read_version,
    "read-lecture-version": lecture.read_version,
    "inspect-lecture-version": lecture.read_version,
    # Current draft lookup by session number (场号查当前稿).
    "read-lecture-session": lecture.read_session,
    "get-lecture-session-script": lecture.read_session,
    "lecture-session-script": lecture.read_session,
    "fetch-lecture-session": lecture.read_session,
    "read-lecture-script": lecture.read_session,
    "get-lecture-script": lecture.read_session,
    "lecture-session": lecture.read_session,
    "read-lecture-by-session": lecture.read_session,
    "fetch-lecture-script-by-session": lecture.read_session,
    "read-lecture-handout": lecture.read_session,
    # Pickup / issuance (领稿 / 签发号) with original-order idempotency.
    "issue-lecture-script": lecture.issue_script,
    "issue-lecture-handout": lecture.issue_script,
    "issue-lecture-copy": lecture.issue_script,
    "pickup-lecture-script": lecture.issue_script,
    "pickup-lecture-handout": lecture.issue_script,
    "claim-lecture-script": lecture.issue_script,
    "claim-lecture-handout": lecture.issue_script,
    "deliver-lecture-script": lecture.issue_script,
    "hand-out-lecture-script": lecture.issue_script,
    "read-lecture-issue": lecture.read_issue,
    "get-lecture-issue": lecture.read_issue,
    "verify-lecture-issue": lecture.read_issue,
    "lookup-lecture-issue": lecture.read_issue,
    "read-lecture-issue-by-no": lecture.read_issue,
    "read-lecture-receipt": lecture.read_issue,
    "get-lecture-receipt": lecture.read_issue,
    "lecture-issue-read": lecture.read_issue,
    "read-lecture-copy": lecture.read_issue,
    "get-lecture-copy": lecture.read_issue,
    "list-lecture-issues": lecture.list_issues,
    # New version after rehearsal capability changes.
    "revise-lecture-version": lecture.revise_version,
    "create-lecture-version": lecture.revise_version,
    "new-lecture-version": lecture.revise_version,
    "publish-lecture-version": lecture.revise_version,
    "update-lecture-version": lecture.revise_version,
    "update-lecture-capabilities": lecture.revise_version,
    "change-lecture-capabilities": lecture.revise_version,
    "revise-lecture-handout": lecture.revise_version,
    "rehearse-lecture": lecture.revise_version,
    # Replanning analysis (per-cap curve) and two-cap decision.
    "analyze-lecture-replan": lecture.analyze_replan,
    "analyze-lecture-replan-curve": lecture.analyze_replan,
    "lecture-replan-analysis": lecture.analyze_replan,
    "analyze-lecture-change": lecture.analyze_replan,
    "query-lecture-replan": lecture.analyze_replan,
    "lecture-replan-curve": lecture.analyze_replan,
    "lecture-replan": lecture.analyze_replan,
    "replan-lecture": lecture.analyze_replan,
    "replan-lecture-sessions": lecture.analyze_replan,
    "compute-lecture-replan": lecture.analyze_replan,
    "analyze-lecture-changes": lecture.analyze_replan,
    "lecture-change-analysis": lecture.analyze_replan,
    "query-lecture-change-plan": lecture.analyze_replan,
    "minimum-lecture-session-changes": lecture.analyze_replan,
    "plan-lecture-replan": lecture.optimize_replan,
    "optimize-lecture-replan": lecture.optimize_replan,
    "optimize-lecture-change-plan": lecture.optimize_replan,
    "resolve-lecture-replan": lecture.optimize_replan,
    "decide-lecture-replan": lecture.optimize_replan,
    "lecture-replan-decision": lecture.optimize_replan,
    "solve-lecture-replan": lecture.optimize_replan,
    "solve-lecture-change-plan": lecture.optimize_replan,
    "resolve-lecture-schedule": lecture.optimize_replan,
    "apply-lecture-replan": lecture.apply_replan,
    "adopt-lecture-replan": lecture.apply_replan,
    "commit-lecture-replan": lecture.apply_replan,
    "activate-lecture-replan": lecture.apply_replan,
    # Chinese operator aliases for the same surface.
    "预览讲义批次": lecture.preview,
    "创建讲义批次": lecture.create_batch,
    "按场号读讲稿": lecture.read_session,
    "签发讲义": lecture.issue_script,
    "凭签发号回读": lecture.read_issue,
    "更新讲义版本": lecture.revise_version,
    "分析换稿方案": lecture.analyze_replan,
    "优化换稿方案": lecture.optimize_replan,
    "应用换稿方案": lecture.apply_replan,
}

ACTIONS = {
    "open-evidence-shelf": releases.create,
    "advance-evidence-clock": releases.advance,
    "edition-change-summary": releases.edition_changes,
    "stage-observatory-weather-bundle": stage,
    "publish-observatory-weather-bundle": releases.publish,
    "register-audience": audiences.grant,
    "revoke-audience": audiences.revoke,
    "show-audience": audiences.inspect,
    "check-audience-export": audiences.check_export,
    "review-audience-transfer": audiences.review_transfer,
    "reader-epoch-history": audiences.replay_summary,
    "compare-audience-epoch": audiences.profile_change,
    "find-observatory-deck-guide": index.answer,
    "verify-reference": index.verify,
    "recheck-proof-set": index.compare_proof_set,
    "diagnose-observatory-checkpoints": index.reconcile,
    "compare-evidence-questions": index.compare,
    "explain-retrieved-excerpts": index.explain,
    "open-observatory-guidance-question": desk.open_file,
    "refine-evidence-question": desk.follow,
    "read-current-evidence": desk.reread,
    "list-evidence-turns": desk.recent_turns,
    "record-evidence-diagnostic": desk.record_diagnostic,
    "diagnostic-run-history": desk.diagnostic_timeline,
    "prepare-evidence-copy": desk.prepare,
    "issue-evidence-copy": desk.issue,
    "withdraw-evidence-copy": desk.withdraw,
} | LECTURE_ACTIONS

# Pickup is explicitly replayable at the transport dedup layer as well as via
# the action's own original-order key; read actions stay volatile.
REPLAY_ACTIONS = {
    name for name, handler in LECTURE_ACTIONS.items()
    if handler is lecture.issue_script
}
