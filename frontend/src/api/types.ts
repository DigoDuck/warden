// Thin, readable aliases over the generated openapi-typescript shapes (src/api/schema.d.ts).
// Pages import from here instead of reaching into `components["schemas"][...]` everywhere.
import type { components } from "./schema";

export type TaskCreate = components["schemas"]["TaskCreate"];
export type TaskOut = components["schemas"]["TaskOut"];
export type TaskListItemOut = components["schemas"]["TaskListItemOut"];
export type TaskListOut = components["schemas"]["TaskListOut"];
export type TaskEventOut = components["schemas"]["TaskEventOut"];
export type TaskEventPage = components["schemas"]["TaskEventPage"];
export type ApprovalOut = components["schemas"]["ApprovalOut"];
export type ApprovalDecisionIn = components["schemas"]["ApprovalDecisionIn"];
export type ValidationError = components["schemas"]["ValidationError"];
export type HTTPValidationError = components["schemas"]["HTTPValidationError"];
export type EvidenceOut = components["schemas"]["EvidenceOut"];
export type EvidenceListOut = components["schemas"]["EvidenceListOut"];
export type VerdictOut = components["schemas"]["VerdictOut"];
export type MetricsSummaryOut = components["schemas"]["MetricsSummaryOut"];
export type StrategyMetricsOut = components["schemas"]["StrategyMetricsOut"];
export type ExperimentListItemOut = components["schemas"]["ExperimentListItemOut"];
export type ExperimentOut = components["schemas"]["ExperimentOut"];
export type AuditEntryOut = components["schemas"]["AuditEntryOut"];
export type AuditListOut = components["schemas"]["AuditListOut"];
export type AuditVerifyOut = components["schemas"]["AuditVerifyOut"];
export type PolicyOut = components["schemas"]["PolicyOut"];
export type PolicySimulateIn = components["schemas"]["PolicySimulateIn"];
export type Decision = components["schemas"]["Decision"];
export type MeOut = components["schemas"]["MeOut"];
export type LoginIn = components["schemas"]["LoginIn"];
export type LoginOut = components["schemas"]["LoginOut"];
export type UserOut = components["schemas"]["UserOut"];
export type UserCreate = components["schemas"]["UserCreate"];
export type UserPatch = components["schemas"]["UserPatch"];
export type PasswordIn = components["schemas"]["PasswordIn"];
