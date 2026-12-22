export function progressSteps(submission) {
  const { status } = submission;
  const resubmitted = submission.round > 1;
  const steps = [{
    key: "submitted", label: resubmitted ? `Resubmitted (round ${submission.round})` : "Submitted", at: submission.submittedAt,
    state: "done", detail: resubmitted ? "We received your changes." : "We received your registration.",
  }];
  if (status === "waiting") {
    steps.push({ key: "review", label: "Under review", state: "pending", detail: "Waiting for an admin to start reviewing your details." });
    return steps;
  }
  steps.push({
    key: "review", label: "Under review", at: submission.reviewStartedAt, state: status === "under_review" ? "current" : "done",
    detail: "An admin is checking your details and documents.",
  });
  if (status === "rejected") {
    steps.push({ key: "rejected", label: "Changes needed", at: submission.decidedAt, state: "rejected", detail: "Fix each flagged item below, then resubmit." });
  }
  if (status === "approved" || status === "live") {
    steps.push({ key: "approved", label: "Approved", at: submission.decidedAt, state: "approved", detail: "Your registration was approved." });
    steps.push(status === "live"
      ? { key: "live", label: "Live", at: submission.liveAt, state: "approved", detail: "Your restaurant is on FoodSight's map and chatbot." }
      : { key: "live", label: "Live", state: "current", detail: "It appears after tonight's update." });
  }
  return steps;
}
