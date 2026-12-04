"use client";

import Link from "next/link";
import {
  ShieldCheck,
  ArrowRight,
  GitBranch,
  Smartphone,
  Lock,
  CheckCircle2,
  BarChart3,
  FileCheck2,
  Scale,
} from "lucide-react";

const PILLARS = [
  {
    icon: BarChart3,
    title: "Explainable Risk & Channel Routing",
    description:
      "Deterministic 0–100 priority scoring with factor-level reason codes, missing-data confidence indicators, and policy-gated routing between digital self-cure and field queues.",
  },
  {
    icon: Smartphone,
    title: "Offline-First Field PWA & Multilingual Notes",
    description:
      "IndexedDB-cached worklists, GPS check-ins with accuracy verification, Hindi/Marathi/English voice capture, and idempotent event sync when connectivity returns.",
  },
  {
    icon: Lock,
    title: "Verified Settlement & Hash-Chained Audit",
    description:
      "Cases close only upon HMAC-verified payment webhooks or borrower spot-cash OTPs, backed by QR-signed PDF receipts and a SHA-256 append-only audit trail.",
  },
];

const WORKFLOW_STEPS = [
  {
    step: "01",
    label: "CSV / LMS Intake",
    detail: "Deduplicated by tenant + loan ID",
  },
  {
    step: "02",
    label: "Explainable Scoring",
    detail: "Weighted DPD, exposure & PTP factors",
  },
  {
    step: "03",
    label: "Geo-Workload Fit",
    detail: "PIN, capacity & language ranking",
  },
  {
    step: "04",
    label: "Field & Digital Act",
    detail: "Quiet-hour nudges & offline PWA",
  },
  {
    step: "05",
    label: "Verified Closure",
    detail: "Idempotent webhook & QR receipt",
  },
];

export default function LandingPage() {
  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 flex flex-col">
      {/* Navigation Bar */}
      <header className="border-b border-slate-800/80 bg-slate-950/90 backdrop-blur sticky top-0 z-30">
        <div className="max-w-7xl mx-auto px-6 py-4 flex items-center justify-between">
          <div className="flex items-center gap-2.5">
            <div className="p-2 bg-emerald-500/10 border border-emerald-500/30 rounded-xl text-emerald-400">
              <ShieldCheck className="w-6 h-6" />
            </div>
            <div>
              <span className="text-lg font-bold tracking-tight">
                RecoverIQ
              </span>
              <span className="ml-2 text-[11px] px-2 py-0.5 rounded-full bg-slate-800 text-slate-300 border border-slate-700">
                FinTech Operations Platform
              </span>
            </div>
          </div>

          <div className="flex items-center gap-3">
            <Link
              href="/login"
              className="text-xs font-medium text-slate-300 hover:text-white px-3 py-2 transition"
            >
              Field Agent PWA
            </Link>
            <Link
              href="/login"
              className="px-4 py-2 bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-semibold rounded-lg transition flex items-center gap-1.5 shadow-lg shadow-emerald-950/50"
            >
              Launch Platform <ArrowRight className="w-3.5 h-3.5" />
            </Link>
          </div>
        </div>
      </header>

      {/* Hero Section */}
      <main className="flex-1">
        <section className="max-w-7xl mx-auto px-6 pt-16 pb-14 text-center">
          <div className="inline-flex items-center gap-2 px-3 py-1 rounded-full bg-emerald-500/10 border border-emerald-500/25 text-emerald-400 text-xs font-medium mb-6">
            <Scale className="w-3.5 h-3.5" />
            Compliance-First Debt Recovery for Banks & NBFCs
          </div>

          <h1 className="text-4xl sm:text-5xl font-extrabold tracking-tight max-w-3xl mx-auto leading-tight">
            One Case. One Trail.{" "}
            <span className="text-emerald-400">Full Recovery Visibility.</span>
          </h1>

          <p className="text-slate-400 text-base sm:text-lg max-w-2xl mx-auto mt-5 leading-relaxed">
            Replace fragmented spreadsheets and unverified field updates with a
            single auditable recovery workflow—combining explainable risk
            scoring, offline-ready agent execution, and server-verified payment
            reconciliation.
          </p>

          <div className="mt-8 flex flex-wrap items-center justify-center gap-4">
            <Link
              href="/login"
              className="px-6 py-3 bg-emerald-600 hover:bg-emerald-500 text-white font-semibold rounded-xl text-sm transition flex items-center gap-2 shadow-xl shadow-emerald-950/60"
            >
              Sign In to Command Center <ArrowRight className="w-4 h-4" />
            </Link>
            <Link
              href="/login"
              className="px-6 py-3 bg-slate-900 hover:bg-slate-800 text-slate-200 border border-slate-700 font-semibold rounded-xl text-sm transition flex items-center gap-2"
            >
              <Smartphone className="w-4 h-4 text-emerald-400" /> Open Field
              Agent Portal
            </Link>
          </div>

          {/* Trust / Operating Principle Strip */}
          <div className="mt-10 flex flex-wrap items-center justify-center gap-6 text-xs text-slate-400">
            <span className="flex items-center gap-1.5">
              <CheckCircle2 className="w-4 h-4 text-emerald-400" /> Multi-Tenant
              RBAC & PII Masking
            </span>
            <span className="flex items-center gap-1.5">
              <CheckCircle2 className="w-4 h-4 text-emerald-400" /> Quiet-Hour &
              Consent Guardrails
            </span>
            <span className="flex items-center gap-1.5">
              <CheckCircle2 className="w-4 h-4 text-emerald-400" /> Idempotent
              Webhook Settlement
            </span>
          </div>
        </section>

        {/* Three Core Pillars */}
        <section className="max-w-7xl mx-auto px-6 py-10">
          <div className="grid grid-cols-1 md:grid-cols-3 gap-6">
            {PILLARS.map((pillar) => {
              const Icon = pillar.icon;
              return (
                <div
                  key={pillar.title}
                  className="bg-slate-900/90 border border-slate-800 rounded-2xl p-6 hover:border-slate-700 transition"
                >
                  <div className="w-10 h-10 rounded-xl bg-emerald-500/10 border border-emerald-500/25 text-emerald-400 flex items-center justify-center mb-4">
                    <Icon className="w-5 h-5" />
                  </div>
                  <h2 className="text-base font-bold text-slate-100">
                    {pillar.title}
                  </h2>
                  <p className="text-xs text-slate-400 mt-2 leading-relaxed">
                    {pillar.description}
                  </p>
                </div>
              );
            })}
          </div>
        </section>

        {/* End-to-End Case Lifecycle Pipeline */}
        <section className="max-w-7xl mx-auto px-6 py-10">
          <div className="bg-slate-900 border border-slate-800 rounded-2xl p-6 sm:p-8">
            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-2 mb-6">
              <div>
                <h2 className="text-sm font-bold uppercase tracking-wider text-emerald-400 flex items-center gap-2">
                  <GitBranch className="w-4 h-4" /> End-to-End Auditable Case
                  Lifecycle
                </h2>
                <p className="text-xs text-slate-400 mt-1">
                  Every state transition, override, and payment callback is
                  recorded on a single shared case.
                </p>
              </div>
              <Link
                href="/login"
                className="text-xs text-emerald-400 hover:text-emerald-300 font-medium flex items-center gap-1"
              >
                Explore Live Sandbox Dataset{" "}
                <FileCheck2 className="w-3.5 h-3.5" />
              </Link>
            </div>

            <div className="grid grid-cols-1 sm:grid-cols-5 gap-4">
              {WORKFLOW_STEPS.map((item) => (
                <div
                  key={item.step}
                  className="bg-slate-950 border border-slate-800/90 rounded-xl p-4"
                >
                  <span className="text-[11px] font-mono font-bold text-emerald-400">
                    STAGE {item.step}
                  </span>
                  <h3 className="text-sm font-semibold text-slate-100 mt-1">
                    {item.label}
                  </h3>
                  <p className="text-xs text-slate-400 mt-1">{item.detail}</p>
                </div>
              ))}
            </div>
          </div>
        </section>
      </main>

      {/* Footer */}
      <footer className="border-t border-slate-800/80 py-6 px-6 text-center text-xs text-slate-500">
        RecoverIQ · Explainable Recovery Operations & Tamper-Evident Audit
        Platform
      </footer>
    </div>
  );
}
