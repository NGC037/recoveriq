"use client";

import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import api from "@/lib/api";
import { useAuthStore } from "@/store/authStore";
import {
  Upload,
  ShieldAlert,
  CheckCircle2,
  RefreshCw,
  LogOut,
  FileSpreadsheet,
  Eye,
  UserCog,
  Lock,
  Smartphone,
  Scale,
  AlertOctagon,
  Search,
} from "lucide-react";
import {
  BarChart,
  Bar,
  XAxis,
  YAxis,
  Tooltip,
  ResponsiveContainer,
  Cell,
} from "recharts";

interface DashboardSummary {
  kpis: {
    total_cases: number;
    resolved_cases: number;
    active_ptps: number;
    verified_recovered_inr: number;
    remaining_exposure_inr: number;
  };
  dpd_buckets: Record<string, number>;
}

interface CaseSummary {
  case_id: string;
  state: string;
  priority_score: number;
  priority_band: "LOW" | "MEDIUM" | "HIGH";
  recommended_channel: string;
  data_confidence: number;
  loan: {
    lender_loan_ref: string;
    overdue_amount: number | string;
    dpd: number;
  };
  borrower: {
    full_name: string;
    pin_code: string;
  };
}

interface Settlement {
  id: string;
  proposed_settlement_amount: number | string;
  waiver_percentage: number | string;
  request_reason: string;
  status: "PENDING_APPROVAL" | "APPROVED" | "REJECTED" | "EXPIRED" | "PAID";
}

interface Grievance {
  id: string;
  ticket_ref: string;
  category: string;
  status: string;
  description: string;
  escalation_level: number;
  sla_due_date: string;
}

interface CompliancePolicy {
  institution_type: string;
  contact_start_hour: number;
  contact_end_hour: number;
  daily_nudge_cap: number;
  require_dra_certification: boolean;
  l2_max_waiver_pct: string;
  l1_max_waiver_pct: string;
}

interface LearningBand {
  risk_band: "HIGH" | "MEDIUM" | "LOW";
  total_cases: number;
  resolved_cases: number;
  resolution_rate_pct: number;
  remaining_overdue_inr: string;
}

interface SentimentCohort {
  state: string;
  city: string;
  status: "VISIBLE" | "SUPPRESSED_SMALL_COHORT";
  sentiment?: string | null;
  distinct_borrowers?: number;
  note_count?: number;
}

interface AuditLog {
  id: string;
  created_at: string;
  action: string;
  entity_type: string;
  prev_hash: string;
  curr_hash: string;
}

interface ChainStatus {
  valid: boolean;
  checked_events?: number;
  events_checked?: number;
  reason?: string;
}

interface AgentCandidate {
  agent_id: string;
  agent_name: string;
  suitability_score: number;
  current_load: number;
  max_capacity: number;
}

interface CaseDetail {
  case: { id: string; version: number; state: string };
  loan: { lender_loan_ref: string };
  borrower: { full_name: string; pin_code: string; city: string };
  latest_risk_assessment: {
    score: number;
    rule_version: string;
    reasons: string[];
  } | null;
  recommended_agents: AgentCandidate[];
}

interface ImportReport {
  total_rows: number;
  created: number;
  updated: number;
  duplicates_in_file: number;
  rejected: unknown[];
}

function getErrorDetail(error: unknown, fallback: string): string {
  if (typeof error === "object" && error !== null && "response" in error) {
    const response = (error as { response?: { data?: { detail?: unknown } } })
      .response;
    if (typeof response?.data?.detail === "string") return response.data.detail;
  }
  return fallback;
}

export default function DashboardPage() {
  const router = useRouter();
  const { user, hydrate, logout } = useAuthStore();

  const [summary, setSummary] = useState<DashboardSummary | null>(null);
  const [cases, setCases] = useState<CaseSummary[]>([]);
  const [settlements, setSettlements] = useState<Settlement[]>([]);
  const [grievances, setGrievances] = useState<Grievance[]>([]);
  const [auditLogs, setAuditLogs] = useState<AuditLog[]>([]);
  const [chainStatus, setChainStatus] = useState<ChainStatus | null>(null);
  const [policyDraft, setPolicyDraft] = useState<CompliancePolicy | null>(null);
  const [learningBands, setLearningBands] = useState<LearningBand[]>([]);
  const [sentimentCohorts, setSentimentCohorts] = useState<SentimentCohort[]>([]);

  const [searchQuery, setSearchQuery] = useState("");
  const [selectedCase, setSelectedCase] = useState<CaseDetail | null>(null);
  const [importReport, setImportReport] = useState<ImportReport | null>(null);
  const [overrideAgent, setOverrideAgent] = useState("");
  const [overrideReason, setOverrideReason] = useState("");
  const [actionAlert, setActionAlert] = useState("");
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    hydrate();
  }, [hydrate]);

  const fetchAllData = useCallback(async () => {
    setLoading(true);
    try {
      const [
        sumRes,
        casesRes,
        setRes,
        grvRes,
        auditRes,
        policyRes,
        learningRes,
        cohortsRes,
      ] = await Promise.all([
        api.get("/dashboards/summary"),
        api.get("/cases"),
        api.get("/settlements"),
        api.get("/grievances"),
        api.get("/audit?limit=15"),
        api.get("/governance/policy"),
        api.get("/dashboards/learning-loop"),
        api.get("/dashboards/sentiment-cohorts"),
      ]);
      setSummary(sumRes.data);
      setCases(casesRes.data);
      setSettlements(setRes.data);
      setGrievances(grvRes.data);
      setAuditLogs(auditRes.data);
      setPolicyDraft(policyRes.data);
      setLearningBands(learningRes.data.bands);
      setSentimentCohorts(cohortsRes.data.cohorts);
    } catch (err) {
      console.error(err);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const token = localStorage.getItem("recoveriq_token");
    if (!token) {
      router.push("/login");
      return;
    }
    const timeoutId = window.setTimeout(() => {
      void fetchAllData();
    }, 0);
    return () => window.clearTimeout(timeoutId);
  }, [router, fetchAllData]);

  const inspectCase = async (caseId: string) => {
    const res = await api.get(`/cases/${caseId}`);
    setSelectedCase(res.data);
    setOverrideAgent(res.data.recommended_agents?.[0]?.agent_id || "");
    setOverrideReason("");
  };

  const handleSavePolicy = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!policyDraft) return;
    try {
      await api.put("/governance/policy", policyDraft);
      setActionAlert("Institutional compliance policy updated.");
      await fetchAllData();
    } catch (err: unknown) {
      setActionAlert(getErrorDetail(err, "Unable to update compliance policy."));
    }
  };

  const handleCsvUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
    const file = e.target.files?.[0];
    if (!file) return;
    const formData = new FormData();
    formData.append("file", file);
    const res = await api.post("/imports/csv?auto_allocate=true", formData);
    setImportReport(res.data);
    await fetchAllData();
  };

  const handleReassign = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedCase || !overrideAgent) return;
    try {
      await api.post(`/cases/${selectedCase.case.id}/reassign`, {
        agent_id: overrideAgent,
        override_reason: overrideReason,
      });
      setActionAlert("Agent assignment updated and logged in audit trail.");
      await inspectCase(selectedCase.case.id);
      await fetchAllData();
    } catch (err: unknown) {
      setActionAlert(getErrorDetail(err, "Reassignment failed."));
    }
  };

  const handleSettlementDecision = async (
    settlementId: string,
    decision: "APPROVED" | "REJECTED",
  ) => {
    try {
      await api.post(`/settlements/${settlementId}/decide`, {
        decision,
        rejection_reason:
          decision === "REJECTED"
            ? "Does not meet recovery threshold"
            : undefined,
      });
      setActionAlert(`Settlement ${decision.toLowerCase()} successfully.`);
      await fetchAllData();
    } catch (err: unknown) {
      setActionAlert(
        getErrorDetail(err, "Settlement action denied by policy."),
      );
    }
  };

  const handleResolveGrievance = async (ticketId: string) => {
    try {
      await api.post(`/grievances/${ticketId}/resolve`, {
        action: "RESOLVE",
        resolution_notes:
          "Reviewed ledger and borrower communication logs; resolved by nodal desk.",
      });
      setActionAlert("Grievance ticket resolved and audited.");
      await fetchAllData();
    } catch (err: unknown) {
      setActionAlert(getErrorDetail(err, "Unable to resolve grievance."));
    }
  };

  const handleReleaseGrievanceHold = async (ticketId: string) => {
    try {
      await api.post(`/grievances/${ticketId}/release`, {
        resume_state: "IN_PROGRESS",
        release_notes:
          "Nodal officer verified grievance resolution; releasing HUMAN_REVIEW hold.",
      });
      setActionAlert(
        "HUMAN_REVIEW hold released; case resumed to IN_PROGRESS.",
      );
      await fetchAllData();
    } catch (err: unknown) {
      setActionAlert(getErrorDetail(err, "Unable to release grievance hold."));
    }
  };

  const handleVerifyAuditChain = async () => {
    try {
      const res = await api.get("/audit/verify");
      setChainStatus(res.data);
    } catch (err: unknown) {
      setActionAlert(getErrorDetail(err, "Audit verification failed."));
    }
  };

  const filteredCases = cases.filter(
    (c) =>
      c.loan.lender_loan_ref
        .toLowerCase()
        .includes(searchQuery.toLowerCase()) ||
      c.borrower.full_name.toLowerCase().includes(searchQuery.toLowerCase()) ||
      c.borrower.pin_code.includes(searchQuery),
  );
  const canEditPolicy = user?.role === "L1_MANAGER" || user?.role === "ADMIN";

  const bucketData = summary
    ? Object.entries(summary.dpd_buckets).map(([bucket, count]) => ({
        bucket,
        count,
      }))
    : [];

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100">
      <header className="border-b border-slate-800 bg-slate-900/80 backdrop-blur px-6 py-4 flex flex-wrap items-center justify-between gap-3">
        <div>
          <h1 className="text-xl font-bold text-emerald-400">
            RecoverIQ Command Center
          </h1>
          <p className="text-xs text-slate-400">
            Logged in as{" "}
            <span className="text-slate-200 font-medium">
              {user?.full_name}
            </span>{" "}
            ({user?.role} · {user?.branch_code})
          </p>
        </div>

        <div className="flex items-center gap-3">
          <button
            onClick={() => router.push("/agent")}
            className="px-3 py-1.5 text-xs bg-slate-800 hover:bg-slate-700 border border-slate-700 rounded-lg flex items-center gap-1.5"
          >
            <Smartphone className="w-3.5 h-3.5 text-emerald-400" /> Field Agent
            PWA
          </button>
          <button
            onClick={fetchAllData}
            className="p-2 bg-slate-800 hover:bg-slate-700 rounded-lg border border-slate-700"
            title="Refresh"
          >
            <RefreshCw className={`w-4 h-4 ${loading ? "animate-spin" : ""}`} />
          </button>
          <button
            onClick={() => {
              logout();
              router.push("/login");
            }}
            className="px-3 py-1.5 text-xs bg-red-500/10 hover:bg-red-500/20 text-red-400 border border-red-500/30 rounded-lg flex items-center gap-1.5"
          >
            <LogOut className="w-3.5 h-3.5" /> Logout
          </button>
        </div>
      </header>

      {actionAlert && (
        <div className="bg-emerald-500/15 border-b border-emerald-500/30 px-6 py-2.5 text-xs text-emerald-300 flex items-center justify-between max-w-7xl mx-auto">
          <span>{actionAlert}</span>
          <button onClick={() => setActionAlert("")} className="underline ml-4">
            Dismiss
          </button>
        </div>
      )}

      <main className="max-w-7xl mx-auto p-6 space-y-6">
        {summary && (
          <div className="grid grid-cols-2 md:grid-cols-5 gap-4">
            <KpiCard title="Active Cases" value={summary.kpis.total_cases} />
            <KpiCard
              title="Verified Resolved"
              value={summary.kpis.resolved_cases}
              accent="text-emerald-400"
            />
            <KpiCard
              title="Active PTPs"
              value={summary.kpis.active_ptps}
              accent="text-amber-400"
            />
            <KpiCard
              title="Verified Recovered"
              value={`₹${summary.kpis.verified_recovered_inr.toLocaleString("en-IN")}`}
              accent="text-emerald-400"
            />
            <KpiCard
              title="Remaining Exposure"
              value={`₹${summary.kpis.remaining_exposure_inr.toLocaleString("en-IN")}`}
              accent="text-rose-400"
            />
          </div>
        )}

        {/* CSV Import + DPD Ageing Chart */}
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 flex flex-col justify-between">
            <div>
              <h2 className="text-sm font-semibold flex items-center gap-2 mb-1">
                <FileSpreadsheet className="w-4 h-4 text-emerald-400" /> Overdue
                Portfolio CSV Intake
              </h2>
              <p className="text-xs text-slate-400 mb-4">
                Validates schema, deduplicates by tenant + loan ID, computes
                explainable scores, and auto-allocates field work.
              </p>
              <label className="cursor-pointer flex items-center justify-center gap-2 w-full py-3 px-4 border border-dashed border-slate-700 hover:border-emerald-500 rounded-lg bg-slate-950/60 text-xs font-medium text-slate-300 transition">
                <Upload className="w-4 h-4 text-emerald-400" />
                Upload Overdue Accounts (.csv)
                <input
                  type="file"
                  accept=".csv"
                  onChange={handleCsvUpload}
                  className="hidden"
                />
              </label>
            </div>

            {importReport && (
              <div className="mt-4 p-3 rounded-lg bg-slate-950 border border-slate-800 text-xs space-y-1">
                <p className="text-emerald-400 font-semibold">
                  Import Complete ({importReport.total_rows} rows)
                </p>
                <p>
                  Created: {importReport.created} · Updated:{" "}
                  {importReport.updated} · Deduplicated:{" "}
                  {importReport.duplicates_in_file}
                </p>
                {importReport.rejected?.length > 0 && (
                  <p className="text-rose-400">
                    Rejected rows: {importReport.rejected.length}
                  </p>
                )}
              </div>
            )}
          </div>

          <div className="lg:col-span-2 bg-slate-900 border border-slate-800 rounded-xl p-5">
            <h2 className="text-sm font-semibold mb-3">
              Portfolio DPD Ageing Distribution
            </h2>
            <div className="h-44">
              <ResponsiveContainer width="100%" height="100%">
                <BarChart data={bucketData}>
                  <XAxis dataKey="bucket" stroke="#94a3b8" fontSize={12} />
                  <YAxis stroke="#94a3b8" fontSize={12} />
                  <Tooltip
                    contentStyle={{
                      backgroundColor: "#0f172a",
                      borderColor: "#1e293b",
                      fontSize: "12px",
                    }}
                  />
                  <Bar dataKey="count" radius={[6, 6, 0, 0]}>
                    {bucketData.map((_, i) => (
                      <Cell
                        key={i}
                        fill={
                          ["#10b981", "#f59e0b", "#f97316", "#ef4444"][i % 4]
                        }
                      />
                    ))}
                  </Bar>
                </BarChart>
              </ResponsiveContainer>
            </div>
          </div>
        </div>

        {/* Case Queue + Explainability & Override Inspector */}
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <div className="lg:col-span-2 bg-slate-900 border border-slate-800 rounded-xl overflow-hidden">
            <div className="px-5 py-3.5 border-b border-slate-800 flex flex-wrap items-center justify-between gap-2">
              <h2 className="text-sm font-semibold">
                Prioritized Shared Recovery Queue ({filteredCases.length})
              </h2>
              <div className="relative">
                <Search className="w-3.5 h-3.5 text-slate-400 absolute left-2.5 top-2" />
                <input
                  type="text"
                  placeholder="Filter loan, borrower, PIN..."
                  value={searchQuery}
                  onChange={(e) => setSearchQuery(e.target.value)}
                  className="pl-8 pr-3 py-1 bg-slate-950 border border-slate-800 rounded-lg text-xs focus:outline-none focus:border-emerald-500"
                />
              </div>
            </div>
            <div className="overflow-x-auto max-h-115">
              <table className="w-full text-left text-xs">
                <thead className="bg-slate-950/70 text-slate-400 sticky top-0">
                  <tr>
                    <th className="px-4 py-3">Loan / Borrower</th>
                    <th className="px-4 py-3">DPD / Overdue</th>
                    <th className="px-4 py-3">Priority Score</th>
                    <th className="px-4 py-3">Channel & State</th>
                    <th className="px-4 py-3">Action</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-800/80">
                  {filteredCases.map((c) => (
                    <tr key={c.case_id} className="hover:bg-slate-800/40">
                      <td className="px-4 py-3">
                        <div className="font-medium text-slate-200">
                          {c.loan.lender_loan_ref}
                        </div>
                        <div className="text-slate-400">
                          {c.borrower.full_name} · {c.borrower.pin_code}
                        </div>
                      </td>
                      <td className="px-4 py-3">
                        <div className="font-semibold text-slate-200">
                          {c.loan.dpd}d
                        </div>
                        <div className="text-slate-400">
                          ₹
                          {Number(c.loan.overdue_amount).toLocaleString(
                            "en-IN",
                          )}
                        </div>
                      </td>
                      <td className="px-4 py-3">
                        <span
                          className={`px-2 py-0.5 rounded-full font-semibold ${
                            c.priority_band === "HIGH"
                              ? "bg-rose-500/15 text-rose-400"
                              : c.priority_band === "MEDIUM"
                                ? "bg-amber-500/15 text-amber-400"
                                : "bg-emerald-500/15 text-emerald-400"
                          }`}
                        >
                          {c.priority_score} ({c.priority_band})
                        </span>
                      </td>
                      <td className="px-4 py-3">
                        <div className="text-slate-200 font-medium">
                          {c.state}
                        </div>
                        <div className="text-[11px] text-slate-400">
                          {c.recommended_channel}
                        </div>
                      </td>
                      <td className="px-4 py-3">
                        <button
                          onClick={() => inspectCase(c.case_id)}
                          className="px-2.5 py-1.5 bg-slate-800 hover:bg-emerald-600 text-slate-200 hover:text-white rounded-md flex items-center gap-1 transition"
                        >
                          <Eye className="w-3.5 h-3.5" /> Inspect
                        </button>
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-5">
            {!selectedCase ? (
              <div className="h-full flex flex-col items-center justify-center text-center text-slate-500 py-16">
                <ShieldAlert className="w-10 h-10 mb-2 opacity-40" />
                <p className="text-sm font-medium">
                  Select any case to inspect
                </p>
                <p className="text-xs mt-1">
                  View factor-level score reasons or override agent allocation
                  with mandatory audit trail.
                </p>
              </div>
            ) : (
              <>
                <div>
                  <div className="flex items-center justify-between">
                    <h3 className="text-sm font-bold text-emerald-400">
                      {selectedCase.loan.lender_loan_ref}
                    </h3>
                    <span className="text-xs px-2 py-0.5 rounded bg-slate-800 text-slate-300">
                      v{selectedCase.case.version} · {selectedCase.case.state}
                    </span>
                  </div>
                  <p className="text-xs text-slate-400 mt-1">
                    {selectedCase.borrower.full_name} · PIN{" "}
                    {selectedCase.borrower.pin_code} (
                    {selectedCase.borrower.city})
                  </p>
                </div>

                {selectedCase.latest_risk_assessment && (
                  <div className="p-3.5 rounded-lg bg-slate-950 border border-slate-800 space-y-2">
                    <div className="flex justify-between text-xs font-semibold">
                      <span>Explainable Risk Score</span>
                      <span className="text-emerald-400">
                        {selectedCase.latest_risk_assessment.score}/100 (
                        {selectedCase.latest_risk_assessment.rule_version})
                      </span>
                    </div>
                    <ul className="space-y-1 text-xs text-slate-300 list-disc pl-4">
                      {selectedCase.latest_risk_assessment.reasons.map(
                        (r: string, i: number) => (
                          <li key={i}>{r}</li>
                        ),
                      )}
                    </ul>
                  </div>
                )}

                <form
                  onSubmit={handleReassign}
                  className="space-y-2.5 pt-2 border-t border-slate-800"
                >
                  <label className="text-xs font-semibold flex items-center gap-1.5 text-slate-200">
                    <UserCog className="w-4 h-4 text-amber-400" /> Agent
                    Allocation / Override
                  </label>
                  <select
                    value={overrideAgent}
                    onChange={(e) => setOverrideAgent(e.target.value)}
                    className="w-full px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                  >
                    <option value="">-- Select Eligible PIN Agent --</option>
                    {selectedCase.recommended_agents?.map((ag) => (
                      <option key={ag.agent_id} value={ag.agent_id}>
                        {ag.agent_name} (Fit: {ag.suitability_score} · Load:{" "}
                        {ag.current_load}/{ag.max_capacity})
                      </option>
                    ))}
                  </select>
                  <input
                    type="text"
                    required
                    placeholder="Mandatory audit reason..."
                    value={overrideReason}
                    onChange={(e) => setOverrideReason(e.target.value)}
                    className="w-full px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                  />
                  <button
                    type="submit"
                    className="w-full py-2 bg-amber-600 hover:bg-amber-500 text-white rounded-lg text-xs font-medium transition"
                  >
                    Assign / Override with Audit Log
                  </button>
                </form>
              </>
            )}
          </div>
        </div>

        {/* Governance Row: Settlement Approvals + Grievance Redressal */}
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          <div className="bg-slate-900 border border-slate-800 rounded-xl p-5">
            <h2 className="text-sm font-semibold flex items-center gap-2 mb-3">
              <Scale className="w-4 h-4 text-amber-400" /> Settlement & Waiver
              Approvals ({settlements.length})
            </h2>
            {settlements.length === 0 ? (
              <p className="text-xs text-slate-500 py-6 text-center">
                No settlement or waiver requests pending.
              </p>
            ) : (
              <div className="space-y-2.5 max-h-60 overflow-y-auto">
                {settlements.map((s) => (
                  <div
                    key={s.id}
                    className="p-3 rounded-lg bg-slate-950 border border-slate-800 text-xs flex items-center justify-between gap-3"
                  >
                    <div>
                      <p className="font-semibold text-slate-200">
                        Offer ₹{s.proposed_settlement_amount}{" "}
                        <span className="text-amber-400">
                          ({s.waiver_percentage}% waiver)
                        </span>
                      </p>
                      <p className="text-slate-400 mt-0.5">
                        {s.request_reason}
                      </p>
                      <span className="inline-block mt-1 px-2 py-0.5 rounded bg-slate-800 text-[10px]">
                        {s.status}
                      </span>
                    </div>
                    {s.status === "PENDING_APPROVAL" && (
                      <div className="flex gap-1.5 shrink-0">
                        <button
                          onClick={() =>
                            handleSettlementDecision(s.id, "APPROVED")
                          }
                          className="px-2.5 py-1 bg-emerald-600 hover:bg-emerald-500 text-white rounded font-medium"
                        >
                          Approve
                        </button>
                        <button
                          onClick={() =>
                            handleSettlementDecision(s.id, "REJECTED")
                          }
                          className="px-2.5 py-1 bg-rose-600/80 hover:bg-rose-600 text-white rounded font-medium"
                        >
                          Reject
                        </button>
                      </div>
                    )}
                  </div>
                ))}
              </div>
            )}
          </div>

          <div className="bg-slate-900 border border-slate-800 rounded-xl p-5">
            <h2 className="text-sm font-semibold flex items-center gap-2 mb-3">
              <AlertOctagon className="w-4 h-4 text-rose-400" /> Borrower
              Grievance Monitor ({grievances.length})
            </h2>
            {grievances.length === 0 ? (
              <p className="text-xs text-slate-500 py-6 text-center">
                No borrower grievances logged.
              </p>
            ) : (
              <div className="space-y-2.5 max-h-60 overflow-y-auto">
                {grievances.map((g) => (
                  <div
                    key={g.id}
                    className="p-3 rounded-lg bg-slate-950 border border-slate-800 text-xs flex items-center justify-between gap-3"
                  >
                    <div>
                      <p className="font-semibold text-rose-300">
                        {g.category}
                      </p>
                      <p className="text-slate-400 mt-0.5">
                        SLA Due: {g.sla_due_date} · Status: {g.status}
                      </p>
                    </div>
                    <div className="flex gap-1.5 shrink-0">
                      {g.status !== "RESOLVED" ? (
                        <button
                          onClick={() => handleResolveGrievance(g.id)}
                          className="px-2.5 py-1 bg-emerald-600 hover:bg-emerald-500 text-white rounded font-medium"
                        >
                          Resolve
                        </button>
                      ) : (
                        <button
                          onClick={() => handleReleaseGrievanceHold(g.id)}
                          className="px-2.5 py-1 bg-amber-600 hover:bg-amber-500 text-white rounded font-medium"
                        >
                          Release Hold
                        </button>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-3 gap-6">
          <section className="bg-slate-900 border border-slate-800 rounded-xl p-5">
            <h2 className="text-sm font-semibold mb-3">
              Institutional Compliance Policy
            </h2>
            {!policyDraft ? (
              <p className="text-xs text-slate-500">Policy is unavailable.</p>
            ) : (
              <form onSubmit={handleSavePolicy} className="space-y-3">
                <div className="grid grid-cols-2 gap-3">
                  <label className="text-xs text-slate-400">
                    Contact start hour
                    <input
                      type="number"
                      min={6}
                      max={12}
                      value={policyDraft.contact_start_hour}
                      readOnly={!canEditPolicy}
                      onChange={(e) =>
                        setPolicyDraft({
                          ...policyDraft,
                          contact_start_hour: Number(e.target.value),
                        })
                      }
                      className="mt-1 w-full px-2.5 py-2 bg-slate-950 border border-slate-800 rounded-lg text-slate-100 read-only:opacity-70"
                    />
                  </label>
                  <label className="text-xs text-slate-400">
                    Contact end hour
                    <input
                      type="number"
                      min={17}
                      max={21}
                      value={policyDraft.contact_end_hour}
                      readOnly={!canEditPolicy}
                      onChange={(e) =>
                        setPolicyDraft({
                          ...policyDraft,
                          contact_end_hour: Number(e.target.value),
                        })
                      }
                      className="mt-1 w-full px-2.5 py-2 bg-slate-950 border border-slate-800 rounded-lg text-slate-100 read-only:opacity-70"
                    />
                  </label>
                  <label className="text-xs text-slate-400">
                    Daily nudge cap
                    <input
                      type="number"
                      min={1}
                      max={5}
                      value={policyDraft.daily_nudge_cap}
                      readOnly={!canEditPolicy}
                      onChange={(e) =>
                        setPolicyDraft({
                          ...policyDraft,
                          daily_nudge_cap: Number(e.target.value),
                        })
                      }
                      className="mt-1 w-full px-2.5 py-2 bg-slate-950 border border-slate-800 rounded-lg text-slate-100 read-only:opacity-70"
                    />
                  </label>
                  <label className="text-xs text-slate-400">
                    L2 max waiver %
                    <input
                      type="number"
                      min={0}
                      max={50}
                      step="0.01"
                      value={policyDraft.l2_max_waiver_pct}
                      readOnly={!canEditPolicy}
                      onChange={(e) =>
                        setPolicyDraft({
                          ...policyDraft,
                          l2_max_waiver_pct: e.target.value,
                        })
                      }
                      className="mt-1 w-full px-2.5 py-2 bg-slate-950 border border-slate-800 rounded-lg text-slate-100 read-only:opacity-70"
                    />
                  </label>
                  <label className="text-xs text-slate-400 col-span-2">
                    L1 max waiver %
                    <input
                      type="number"
                      min={0}
                      max={75}
                      step="0.01"
                      value={policyDraft.l1_max_waiver_pct}
                      readOnly={!canEditPolicy}
                      onChange={(e) =>
                        setPolicyDraft({
                          ...policyDraft,
                          l1_max_waiver_pct: e.target.value,
                        })
                      }
                      className="mt-1 w-full px-2.5 py-2 bg-slate-950 border border-slate-800 rounded-lg text-slate-100 read-only:opacity-70"
                    />
                  </label>
                </div>
                {canEditPolicy && (
                  <button
                    type="submit"
                    className="w-full py-2 bg-emerald-700 hover:bg-emerald-600 text-white rounded-lg text-xs font-semibold"
                  >
                    Update Policy
                  </button>
                )}
              </form>
            )}
          </section>

          <section className="bg-slate-900 border border-slate-800 rounded-xl p-5">
            <h2 className="text-sm font-semibold mb-3">
              Learning Loop Outcomes by Risk Band
            </h2>
            <div className="space-y-2.5">
              {learningBands.map((band) => (
                <div
                  key={band.risk_band}
                  className="p-3 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                >
                  <div className="flex items-center justify-between">
                    <span className="font-semibold text-slate-200">
                      {band.risk_band}
                    </span>
                    <span className="text-emerald-400">
                      {band.resolution_rate_pct}% resolved
                    </span>
                  </div>
                  <p className="mt-1 text-slate-400">
                    {band.resolved_cases}/{band.total_cases} cases · Remaining
                    exposure ₹
                    {Number(band.remaining_overdue_inr).toLocaleString("en-IN")}
                  </p>
                </div>
              ))}
              {learningBands.length === 0 && (
                <p className="text-xs text-slate-500">No outcome data available.</p>
              )}
            </div>
          </section>

          <section className="bg-slate-900 border border-slate-800 rounded-xl p-5">
            <h2 className="text-sm font-semibold mb-1">
              Privacy-Safe Sentiment Cohorts
            </h2>
            <p className="text-[11px] text-slate-500 mb-3">
              Cohorts with fewer than five distinct borrowers are suppressed.
            </p>
            <div className="space-y-2.5 max-h-72 overflow-y-auto">
              {sentimentCohorts.map((cohort, index) => (
                <div
                  key={`${cohort.state}-${cohort.city}-${cohort.sentiment ?? "suppressed"}-${index}`}
                  className="p-3 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                >
                  <p className="font-semibold text-slate-200">
                    {cohort.city}, {cohort.state}
                  </p>
                  {cohort.status === "SUPPRESSED_SMALL_COHORT" ? (
                    <p className="mt-1 text-amber-400">
                      SUPPRESSED_SMALL_COHORT
                    </p>
                  ) : (
                    <p className="mt-1 text-slate-400">
                      {cohort.sentiment ?? "Unclassified"} ·{" "}
                      {cohort.distinct_borrowers} borrowers · {cohort.note_count} notes
                    </p>
                  )}
                </div>
              ))}
              {sentimentCohorts.length === 0 && (
                <p className="text-xs text-slate-500">No sentiment cohorts available.</p>
              )}
            </div>
          </section>
        </div>

        {/* Hash-Chained Audit Flight Recorder with Tamper Verification */}
        <div className="bg-slate-900 border border-slate-800 rounded-xl p-5">
          <div className="flex flex-wrap items-center justify-between gap-2 mb-3">
            <h2 className="text-sm font-semibold flex items-center gap-2">
              <Lock className="w-4 h-4 text-emerald-400" /> Tamper-Evident Audit
              Flight Recorder (SHA-256 Hash-Chained)
            </h2>
            <div className="flex items-center gap-3">
              {chainStatus && (
                <span
                  className={`text-xs px-2.5 py-1 rounded-full font-semibold ${
                    chainStatus.valid
                      ? "bg-emerald-500/15 text-emerald-400 border border-emerald-500/30"
                      : "bg-rose-500/15 text-rose-400 border border-rose-500/30"
                  }`}
                >
                  {chainStatus.valid
                    ? `Verified Intact (${chainStatus.checked_events} links)`
                    : `TAMPER DETECTED: ${chainStatus.reason}`}
                </span>
              )}
              <button
                onClick={handleVerifyAuditChain}
                className="px-3 py-1.5 bg-slate-800 hover:bg-slate-700 border border-slate-700 rounded-lg text-xs font-medium text-emerald-400 flex items-center gap-1.5"
              >
                <CheckCircle2 className="w-3.5 h-3.5" /> Verify SHA-256 Chain
              </button>
            </div>
          </div>

          <div className="overflow-x-auto">
            <table className="w-full text-left text-xs">
              <thead className="text-slate-400 border-b border-slate-800">
                <tr>
                  <th className="pb-2">Timestamp</th>
                  <th className="pb-2">Action</th>
                  <th className="pb-2">Entity</th>
                  <th className="pb-2">Prev Hash</th>
                  <th className="pb-2">Current SHA-256</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/60 font-mono text-[11px]">
                {auditLogs.map((ev) => (
                  <tr key={ev.id}>
                    <td className="py-2 text-slate-400">
                      {new Date(ev.created_at).toLocaleTimeString()}
                    </td>
                    <td className="py-2 text-emerald-400 font-semibold">
                      {ev.action}
                    </td>
                    <td className="py-2 text-slate-300">{ev.entity_type}</td>
                    <td className="py-2 text-slate-500">{ev.prev_hash}</td>
                    <td className="py-2 text-slate-300">{ev.curr_hash}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      </main>
    </div>
  );
}

function KpiCard({
  title,
  value,
  accent = "text-slate-100",
}: {
  title: string;
  value: string | number;
  accent?: string;
}) {
  return (
    <div className="bg-slate-900 border border-slate-800 rounded-xl p-4">
      <p className="text-xs text-slate-400">{title}</p>
      <p className={`text-xl font-bold mt-1 ${accent}`}>{value}</p>
    </div>
  );
}
