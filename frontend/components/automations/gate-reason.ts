// Turns the backend's free-form `gate_reason` blob into a structured,
// human-readable explanation of *why* a run was escalated rather than
// auto-applied. Pure logic, no JSX, so it can be reused by the run list
// (short chip/label) and the run detail page (full root-cause panel).

export interface EscalationSummary {
  /** Short root-cause headline, e.g. "Blocked red line triggered" */
  title: string;
  /** One or two sentence explanation in plain language */
  detail: string;
  zone?: string;
  slaHours?: number;
  approverRole?: string;
  approverSource?: string;
  redLineKey?: string;
  requiredInfo: string[];
  qualityFailure?: boolean;
}

function formatKey(key: string): string {
  return key.replace(/-/g, ' ');
}

function formatRole(role?: string): string {
  if (!role) return 'a reviewer';
  return role.replace(/_/g, ' ');
}

export function summarizeGateReason(
  reason: Record<string, unknown> | undefined | null
): EscalationSummary | null {
  if (!reason || Object.keys(reason).length === 0) return null;

  const approverSource = typeof reason.approver_source === 'string' ? reason.approver_source : undefined;
  const redLineKey = typeof reason.red_line_key === 'string' ? reason.red_line_key : undefined;
  const requiredInfoRaw = reason.required_info;
  const requiredInfo = Array.isArray(requiredInfoRaw)
    ? requiredInfoRaw.filter((x): x is string => typeof x === 'string')
    : [];
  const zone = typeof reason.worst_zone === 'string' ? reason.worst_zone : undefined;
  const slaHours = typeof reason.sla_hours === 'number' ? reason.sla_hours : undefined;
  const approverRole = typeof reason.approver_role === 'string' ? reason.approver_role : undefined;
  const qualityFailure = reason.quality_failure === true;

  let title = 'Escalated for manual review';
  let detail = 'This run did not meet the criteria for automatic application.';

  if (approverSource === 'block_red_line' || approverSource === 'red_line') {
    title = 'Blocked red line triggered';
    detail = redLineKey
      ? `The playbook's hard red line "${formatKey(redLineKey)}" was matched in this contract — a position the organization will not accept without sign-off.`
      : "A non-negotiable playbook red line was matched in this contract.";
  } else if (approverSource === 'escalation_matrix') {
    title = 'Escalation matrix triggered';
    detail = `The clause landed in the ${zone ?? 'red'} risk zone, which the escalation matrix routes to ${formatRole(approverRole)} instead of auto-applying.`;
  } else if (approverSource === 'position') {
    title = 'Playbook position requires sign-off';
    detail = "The negotiated position on this clause falls outside what can be auto-applied and needs legal sign-off.";
  }

  return {
    title,
    detail,
    zone,
    slaHours,
    approverRole,
    approverSource,
    redLineKey,
    requiredInfo,
    qualityFailure,
  };
}
