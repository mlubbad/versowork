import type { PlanItem } from "../api/events";

// The task_plan tool's current plan, rendered from the latest plan_update event (each
// event carries the FULL plan, so this always shows the authoritative current state).
export function PlanCard({ items }: { items: PlanItem[] }) {
  const mark = (status: string) =>
    status === "completed" ? "✓" : status === "in_progress" ? "▸" : "○";
  const doneCount = items.filter((it) => it.status === "completed").length;
  const pct = items.length > 0 ? Math.round((doneCount / items.length) * 100) : 0;
  return (
    <div className="buddy-plan-wrap">
      <div className="buddy-plan-head">
        <span className="buddy-plan-title">Plan</span>
        <span className="buddy-plan-count">
          {doneCount} of {items.length} completed
        </span>
      </div>
      <div className="buddy-plan-track" aria-hidden="true">
        <div className="buddy-plan-fill" style={{ width: `${pct}%` }} />
      </div>
      <ul className="plan-card">
        {items.map((it) => (
          <li key={it.id} data-status={it.status}>
            <span className="plan-card-mark" aria-hidden="true">{mark(it.status)}</span>
            <span className="sr-only">{it.status.replace(/_/g, " ")}</span>
            <span className="plan-card-subject">{it.subject}</span>
          </li>
        ))}
      </ul>
    </div>
  );
}
