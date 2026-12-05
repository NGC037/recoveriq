"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import { useRouter } from "next/navigation";
import api from "@/lib/api";
import { useAuthStore } from "@/store/authStore";
import {
  enforceOfflineCacheIsolation,
  offlineDb,
  CachedCase,
} from "@/lib/offlineDb";
import { captureDeviceLocation, GpsReading } from "@/lib/geolocation";
import {
  MapPin,
  Wifi,
  WifiOff,
  RefreshCw,
  Mic,
  Square,
  Send,
  CalendarCheck,
  Banknote,
  ShieldAlert,
  CheckCircle2,
  Phone,
  LayoutDashboard,
  LogOut,
  Scale,
} from "lucide-react";

interface VoiceResult {
  transcript: string | null;
  transcript_status?: string;
  intelligence?: { sentiment_label?: string; reason_category?: string };
}

interface SpotIntent {
  payment_id: string;
  sandbox_borrower_otp?: string;
}

function getErrorDetail(error: unknown, fallback: string): string {
  if (typeof error === "object" && error !== null && "response" in error) {
    const response = (error as { response?: { data?: { detail?: unknown } } })
      .response;
    if (typeof response?.data?.detail === "string") return response.data.detail;
  }
  return fallback;
}

function generateUuid(): string {
  return typeof crypto !== "undefined" && crypto.randomUUID
    ? crypto.randomUUID()
    : `evt_${Date.now()}_${Math.random().toString(36).slice(2, 9)}`;
}

export default function AgentPwaPage() {
  const router = useRouter();
  const { user, hydrate, logout } = useAuthStore();
  const userId = user?.id;

  const [cases, setCases] = useState<CachedCase[]>([]);
  const [selectedCase, setSelectedCase] = useState<CachedCase | null>(null);
  const [isOnline, setIsOnline] = useState<boolean>(() =>
    typeof navigator !== "undefined" ? navigator.onLine : true,
  );
  const [simulateOffline, setSimulateOffline] = useState<boolean>(false);
  const [pendingCount, setPendingCount] = useState<number>(0);
  const [conflictCount, setConflictCount] = useState<number>(0);
  const [syncMessage, setSyncMessage] = useState<string>("");
  const [loading, setLoading] = useState<boolean>(true);

  const [gps, setGps] = useState<GpsReading | null>(null);
  const [visitOutcome, setVisitOutcome] = useState("MET_BORROWER");
  const [actionBanner, setActionBanner] = useState("");

  const [noteLang, setNoteLang] = useState("hi");
  const [noteText, setNoteText] = useState("");
  const [isRecording, setIsRecording] = useState(false);
  const [voiceResult, setVoiceResult] = useState<VoiceResult | null>(null);
  const mediaRecorderRef = useRef<MediaRecorder | null>(null);
  const audioChunksRef = useRef<Blob[]>([]);

  const [ptpAmount, setPtpAmount] = useState("");
  const [ptpDate, setPtpDate] = useState("");

  const [spotCashAmount, setSpotCashAmount] = useState("");
  const [spotIntent, setSpotIntent] = useState<SpotIntent | null>(null);
  const [spotOtpInput, setSpotOtpInput] = useState("");

  const [settleAmount, setSettleAmount] = useState("");
  const [settleReason, setSettleReason] = useState("");
  const [grievanceCategory, setGrievanceCategory] = useState("WRONG_BALANCE");
  const [grievanceDesc, setGrievanceDesc] = useState("");

  const effectiveOnline = isOnline && !simulateOffline;

  useEffect(() => {
    hydrate();
    if (typeof window !== "undefined" && "serviceWorker" in navigator) {
      navigator.serviceWorker.register("/sw.js").catch(() => {});
    }
  }, [hydrate]);

  const refreshPendingCount = useCallback(async () => {
    if (!userId) {
      setPendingCount(0);
      setConflictCount(0);
      return;
    }
    await enforceOfflineCacheIsolation(userId);
    const userEvents = await offlineDb.eventQueue
      .where("user_id")
      .equals(userId)
      .toArray();
    setPendingCount(userEvents.filter((event) => event.status === "PENDING").length);
    setConflictCount(userEvents.filter((event) => event.status === "CONFLICT").length);
  }, [userId]);

  const loadWorklist = useCallback(async () => {
    if (!userId) return;
    setLoading(true);
    try {
      await enforceOfflineCacheIsolation(userId);
      const res = await api.get("/cases");
      const cachedCases: CachedCase[] = res.data.map((item: CachedCase) => ({
        ...item,
        user_id: userId,
        cached_at: Date.now(),
      }));
      setCases(cachedCases);
      setSelectedCase((current) => {
        if (!cachedCases.length) return null;
        return current &&
          cachedCases.some((item) => item.case_id === current.case_id)
          ? current
          : cachedCases[0];
      });
      const existingKeys = await offlineDb.assignedCases
        .where("user_id")
        .equals(userId)
        .primaryKeys();
      if (existingKeys.length > 0) {
        await offlineDb.assignedCases.bulkDelete(existingKeys);
      }
      await offlineDb.assignedCases.bulkPut(cachedCases);
    } catch {
      await enforceOfflineCacheIsolation(userId);
      const cached = await offlineDb.assignedCases
        .where("user_id")
        .equals(userId)
        .sortBy("priority_score");
      cached.reverse();
      setCases(cached);
      setSelectedCase((current) => {
        if (!cached.length) return null;
        return current &&
          cached.some((item) => item.case_id === current.case_id)
          ? current
          : cached[0];
      });
    } finally {
      setLoading(false);
    }
  }, [userId]);

  useEffect(() => {
    const token = localStorage.getItem("recoveriq_token");
    if (!token) {
      router.push("/login");
      return;
    }
    const timeoutId = window.setTimeout(() => {
      void loadWorklist();
      void refreshPendingCount();
    }, 0);
    return () => window.clearTimeout(timeoutId);
  }, [router, userId, loadWorklist, refreshPendingCount]);

  const handleSyncQueue = useCallback(async () => {
    if (!userId) return;
    await enforceOfflineCacheIsolation(userId);
    const pending = await offlineDb.eventQueue
      .where("user_id")
      .equals(userId)
      .filter((event) => event.status === "PENDING")
      .toArray();
    if (pending.length === 0) {
      setSyncMessage("All offline events are already synchronized.");
      return;
    }
    try {
      const batch = pending.map((ev) => ({
        type: ev.event_type,
        case_id: ev.case_id,
        client_event_id: ev.client_event_id,
        expected_version: ev.expected_version,
        ...ev.payload,
      }));
      const res = await api.post("/sync/events", { events: batch });
      for (const item of res.data.results) {
        const match = pending.find(
          (p) => p.client_event_id === item.client_event_id,
        );
        if (match?.id) {
          const isConflict = item.status === "CONFLICT_VERSION_MISMATCH";
          const isDenied = item.status.startsWith("DENIED_");
          await offlineDb.eventQueue.update(match.id, {
            status: isConflict ? "CONFLICT" : isDenied ? "FAILED" : "PENDING",
            error_detail: isConflict
              ? `Server case version ${item.server_version} is newer. Refresh and reconcile before retrying.`
              : isDenied
                ? `Server rejected event (${item.status}).`
                : undefined,
          });
          if (!isConflict && !isDenied) {
            await offlineDb.eventQueue.delete(match.id);
          }
        }
      }
      await refreshPendingCount();
      await loadWorklist();
      const conflicts = res.data.results.filter(
        (item: { status: string }) => item.status === "CONFLICT_VERSION_MISMATCH",
      ).length;
      setSyncMessage(conflicts > 0
        ? `${conflicts} event(s) need version reconciliation before syncing.`
        : `Synced ${res.data.synced_count} event(s) idempotently to PostgreSQL.`);
    } catch (error) {
      console.error("Offline event synchronization failed.", error);
      setSyncMessage(
        "Sync failed—network unreachable. Events remain safely queued.",
      );
    }
  }, [loadWorklist, refreshPendingCount, userId]);

  const handleRefreshAndReconcile = useCallback(async () => {
    if (!userId) return;
    try {
      await enforceOfflineCacheIsolation(userId);
      const res = await api.get("/cases");
      const latestCases: CachedCase[] = res.data.map((item: CachedCase) => ({
        ...item,
        user_id: userId,
        cached_at: Date.now(),
      }));
      const existingKeys = await offlineDb.assignedCases
        .where("user_id")
        .equals(userId)
        .primaryKeys();
      if (existingKeys.length > 0) {
        await offlineDb.assignedCases.bulkDelete(existingKeys);
      }
      await offlineDb.assignedCases.bulkPut(latestCases);
      const latestById = new Map(
        latestCases.map((item) => [item.case_id, item]),
      );
      const conflicts = await offlineDb.eventQueue
        .where("user_id")
        .equals(userId)
        .filter((event) => event.status === "CONFLICT")
        .toArray();
      for (const event of conflicts) {
        const latestCase = latestById.get(event.case_id);
        if (!latestCase || event.id === undefined) continue;
        await offlineDb.eventQueue.update(event.id, {
          expected_version: latestCase.version,
          status: "PENDING",
          error_detail: undefined,
        });
      }
      setCases(latestCases);
      setSelectedCase((current) =>
        current ? latestById.get(current.case_id) ?? latestCases[0] ?? null : latestCases[0] ?? null,
      );
      await refreshPendingCount();
      setSyncMessage("Latest cases loaded; reconciled events are being retried.");
      await handleSyncQueue();
    } catch (error) {
      console.error("Unable to refresh and reconcile sync conflicts.", error);
      setSyncMessage("Unable to refresh cases. Conflicted events remain queued.");
    }
  }, [handleSyncQueue, refreshPendingCount, userId]);

  useEffect(() => {
    const goOnline = () => {
      setIsOnline(true);
      void handleSyncQueue();
    };
    const goOffline = () => setIsOnline(false);
    window.addEventListener("online", goOnline);
    window.addEventListener("offline", goOffline);
    return () => {
      window.removeEventListener("online", goOnline);
      window.removeEventListener("offline", goOffline);
    };
  }, [handleSyncQueue]);

  const handleCheckIn = async (isSos = false) => {
    if (!selectedCase) return;
    const reading = await captureDeviceLocation();
    setGps(reading);

    const eventId = generateUuid();
    const payload = {
      client_event_id: eventId,
      latitude: reading.latitude,
      longitude: reading.longitude,
      accuracy_meters: reading.accuracy_meters,
      is_mock_location: false,
      outcome: isSos ? "SAFETY_SOS_EMERGENCY" : visitOutcome,
      is_sos_triggered: isSos,
    };

    if (!effectiveOnline) {
      if (!userId) return;
      await enforceOfflineCacheIsolation(userId);
      await offlineDb.eventQueue.add({
        client_event_id: eventId,
        user_id: userId,
        event_type: "VISIT",
        case_id: selectedCase.case_id,
        expected_version: selectedCase.version,
        payload,
        created_at: new Date().toISOString(),
        status: "PENDING",
      });
      await refreshPendingCount();
      setActionBanner(
        `Offline Visit Saved (${reading.gps_status}). Queued in IndexedDB for sync.`,
      );
      return;
    }

    const res = await api.post(
      `/cases/${selectedCase.case_id}/visits`,
      payload,
    );
    setActionBanner(
      isSos
        ? `SOS ALERT DISPATCHED (${res.data.gps_status}) to Level-2 Manager!`
        : `Visit Logged · GPS: ${res.data.gps_status} · Case State: ${res.data.case_state}`,
    );
    await loadWorklist();
  };

  const handleSaveNote = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedCase || !noteText.trim()) return;
    const eventId = generateUuid();
    const payload = {
      client_event_id: eventId,
      language: noteLang,
      raw_text: noteText,
    };

    if (!effectiveOnline) {
      if (!userId) return;
      await enforceOfflineCacheIsolation(userId);
      await offlineDb.eventQueue.add({
        client_event_id: eventId,
        user_id: userId,
        event_type: "NOTE",
        case_id: selectedCase.case_id,
        expected_version: selectedCase.version,
        payload,
        created_at: new Date().toISOString(),
        status: "PENDING",
      });
      await refreshPendingCount();
      setNoteText("");
      setActionBanner("Offline borrower note saved to IndexedDB queue.");
      return;
    }

    const res = await api.post(`/cases/${selectedCase.case_id}/notes`, payload);
    setVoiceResult({
      transcript: noteText,
      transcript_status: "APPROVED",
      intelligence: res.data.intelligence,
    });
    setNoteText("");
    setActionBanner("Borrower note saved & classified.");
  };

  const startVoiceRecording = async () => {
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const recorder = new MediaRecorder(stream);
      audioChunksRef.current = [];
      recorder.ondataavailable = (e) => {
        if (e.data.size > 0) audioChunksRef.current.push(e.data);
      };
      recorder.onstop = async () => {
        const audioBlob = new Blob(audioChunksRef.current, {
          type: "audio/webm",
        });
        stream.getTracks().forEach((t) => t.stop());
        if (!selectedCase) return;

        const formData = new FormData();
        formData.append("client_event_id", generateUuid());
        formData.append(
          "language",
          noteLang === "mr" ? "mr-IN" : noteLang === "en" ? "en-IN" : "hi-IN",
        );
        formData.append("audio", audioBlob, "borrower_note.webm");

        const res = await api.post(
          `/cases/${selectedCase.case_id}/voice-notes`,
          formData,
        );
        setVoiceResult(res.data);
        setActionBanner("Voice note transcribed & analyzed.");
      };
      mediaRecorderRef.current = recorder;
      recorder.start();
      setIsRecording(true);
    } catch {
      setActionBanner(
        "Microphone permission unavailable. Use text note capture below.",
      );
    }
  };

  const stopVoiceRecording = () => {
    mediaRecorderRef.current?.stop();
    setIsRecording(false);
  };

  const handleCreatePtp = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedCase || !ptpAmount || !ptpDate) return;
    await api.post(`/cases/${selectedCase.case_id}/ptp`, {
      promised_amount: Number(ptpAmount),
      promised_date: ptpDate,
    });
    setActionBanner(
      `Promise-to-Pay of ₹${ptpAmount} scheduled for ${ptpDate}.`,
    );
    setPtpAmount("");
    setPtpDate("");
    await loadWorklist();
  };

  const handleInitiateSpotCash = async () => {
    if (!selectedCase || !spotCashAmount) return;
    try {
      const res = await api.post("/payments/intents", {
        case_id: selectedCase.case_id,
        amount: Number(spotCashAmount),
        mode: "SPOT_CASH_OTP",
      });
      setSpotIntent(res.data);
      setActionBanner(
        `6-Digit Borrower OTP generated (Sandbox OTP: ${res.data.sandbox_borrower_otp}).`,
      );
    } catch (err: unknown) {
      setActionBanner(getErrorDetail(err, "Unable to initiate spot cash."));
    }
  };

  const handleConfirmSpotCashOtp = async () => {
    if (!spotIntent || !spotOtpInput) return;
    try {
      const res = await api.post("/payments/spot-cash/confirm", {
        payment_id: spotIntent.payment_id,
        otp: spotOtpInput,
      });
      setActionBanner(
        `Spot-Cash Verified! State: ${res.data.case_state} · Remaining: ₹${res.data.remaining_overdue}`,
      );
      setSpotIntent(null);
      setSpotOtpInput("");
      setSpotCashAmount("");
      await loadWorklist();
    } catch (err: unknown) {
      setActionBanner(getErrorDetail(err, "OTP verification failed."));
    }
  };

  const handleRequestSettlement = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedCase || !settleAmount || !settleReason) return;
    try {
      const validUntil = new Date(Date.now() + 7 * 86400000)
        .toISOString()
        .split("T")[0];
      const res = await api.post("/settlements", {
        case_id: selectedCase.case_id,
        proposed_settlement_amount: Number(settleAmount),
        valid_until: validUntil,
        request_reason: settleReason,
      });
      setActionBanner(
        `Settlement offer submitted (${res.data.waiver_percentage}% waiver) for Manager approval.`,
      );
      setSettleAmount("");
      setSettleReason("");
    } catch (err: unknown) {
      setActionBanner(getErrorDetail(err, "Settlement request failed."));
    }
  };

  const handleLogGrievance = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!selectedCase || !grievanceDesc.trim()) return;
    if (!effectiveOnline) {
      setActionBanner("Connect to the internet to log a borrower grievance.");
      return;
    }

    try {
      const res = await api.post("/grievances", {
        case_id: selectedCase.case_id,
        category: grievanceCategory,
        description: grievanceDesc,
      });
      setActionBanner(
        `Grievance logged (${res.data.ticket_id.slice(0, 8)}). Case placed on HUMAN_REVIEW hold.`,
      );
      setGrievanceDesc("");
      setSelectedCase((current) =>
        current?.case_id === selectedCase.case_id
          ? { ...current, state: res.data.case_state }
          : current,
      );
      await loadWorklist();
    } catch (err: unknown) {
      setActionBanner(
        getErrorDetail(err, "Unable to log borrower grievance."),
      );
    }
  };

  return (
    <div className="min-h-screen bg-slate-950 text-slate-100 flex flex-col">
      <header className="bg-slate-900 border-b border-slate-800 px-4 sm:px-6 py-3.5 sticky top-0 z-20">
        <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-3">
          <div>
            <h1 className="text-lg font-bold text-emerald-400">
              RecoverIQ Field Execution
            </h1>
            <p className="text-xs text-slate-400">
              {user?.full_name || "Field Agent"} · {user?.branch_code} (
              {user?.role})
            </p>
          </div>

          <div className="flex items-center gap-2.5">
            <button
              onClick={() => setSimulateOffline(!simulateOffline)}
              className={`px-3 py-1.5 rounded-full text-xs font-semibold flex items-center gap-1.5 border transition ${
                effectiveOnline
                  ? "bg-emerald-500/10 text-emerald-400 border-emerald-500/30"
                  : "bg-amber-500/15 text-amber-400 border-amber-500/30"
              }`}
            >
              {effectiveOnline ? (
                <Wifi className="w-3.5 h-3.5" />
              ) : (
                <WifiOff className="w-3.5 h-3.5" />
              )}
              {effectiveOnline ? "Online" : "Offline Mode"}
            </button>

            <button
              onClick={loadWorklist}
              className="p-2 bg-slate-800 hover:bg-slate-700 border border-slate-700 rounded-lg text-slate-300"
              title="Refresh Worklist"
            >
              <RefreshCw
                className={`w-4 h-4 ${loading ? "animate-spin" : ""}`}
              />
            </button>

            {user?.role !== "AGENT" && (
              <button
                onClick={() => router.push("/dashboard")}
                className="px-3 py-1.5 text-xs bg-slate-800 hover:bg-slate-700 border border-slate-700 rounded-lg text-slate-200 flex items-center gap-1.5"
              >
                <LayoutDashboard className="w-3.5 h-3.5 text-emerald-400" />{" "}
                Command Center
              </button>
            )}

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
        </div>
      </header>

      {(pendingCount > 0 || syncMessage) && (
        <div className="bg-amber-500/10 border-b border-amber-500/30 px-4 sm:px-6 py-2.5 text-xs">
          <div className="max-w-7xl mx-auto flex items-center justify-between">
            <span className="text-amber-300 font-medium">
              {pendingCount > 0
                ? `${pendingCount} offline event(s) queued in IndexedDB pending sync`
                : syncMessage}
            </span>
            {pendingCount > 0 && effectiveOnline && (
              <button
                onClick={handleSyncQueue}
                className="px-3 py-1 bg-amber-600 hover:bg-amber-500 text-white rounded-md font-semibold flex items-center gap-1.5"
              >
                <RefreshCw className="w-3.5 h-3.5" /> Sync Now
              </button>
            )}
          </div>
        </div>
      )}

      {conflictCount > 0 && (
        <div className="bg-rose-500/10 border-b border-rose-500/30 px-4 sm:px-6 py-2.5 text-xs">
          <div className="max-w-7xl mx-auto flex flex-wrap items-center justify-between gap-2">
            <span className="text-rose-300 font-semibold">
              Sync Conflict Detected — Refresh &amp; Reconcile ({conflictCount})
            </span>
            {effectiveOnline && (
              <button
                onClick={handleRefreshAndReconcile}
                className="px-3 py-1 bg-rose-700 hover:bg-rose-600 text-white rounded-md font-semibold flex items-center gap-1.5"
              >
                <RefreshCw className="w-3.5 h-3.5" /> Refresh &amp; Reconcile
              </button>
            )}
          </div>
        </div>
      )}

      {actionBanner && (
        <div className="bg-emerald-500/15 border-b border-emerald-500/30 px-4 sm:px-6 py-2.5 text-xs text-emerald-300">
          <div className="max-w-7xl mx-auto flex items-center gap-2">
            <CheckCircle2 className="w-4 h-4 shrink-0" />
            <span>{actionBanner}</span>
          </div>
        </div>
      )}

      <main className="flex-1 max-w-7xl w-full mx-auto p-4 sm:p-6">
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
          <div className="lg:col-span-5 space-y-3">
            <div className="flex items-center justify-between">
              <h2 className="text-xs font-bold uppercase tracking-wider text-slate-400">
                Prioritized Field Worklist ({cases.length})
              </h2>
              <span className="text-[11px] text-slate-500">
                IndexedDB Offline Ready
              </span>
            </div>

            {cases.length === 0 ? (
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-6 text-center text-xs text-slate-400 space-y-2">
                <p className="font-medium text-slate-200">
                  No field cases assigned to this user yet.
                </p>
                <p>
                  Log in as{" "}
                  <span className="text-emerald-400 font-mono">
                    agent1@recoveriq.in
                  </span>{" "}
                  or assign cases from the Command Center.
                </p>
              </div>
            ) : (
              <div className="space-y-3 max-h-[calc(100vh-190px)] overflow-y-auto pr-1">
                {cases.map((c) => {
                  const isSelected = selectedCase?.case_id === c.case_id;
                  return (
                    <div
                      key={c.case_id}
                      onClick={() => {
                        setSelectedCase(c);
                        setActionBanner("");
                        setVoiceResult(null);
                        setGps(null);
                      }}
                      className={`border rounded-xl p-4 cursor-pointer transition space-y-2 ${
                        isSelected
                          ? "bg-slate-900 border-emerald-500 shadow-lg shadow-emerald-950/30"
                          : "bg-slate-900/70 border-slate-800 hover:border-slate-700"
                      }`}
                    >
                      <div className="flex items-center justify-between">
                        <span className="text-sm font-bold text-slate-100">
                          {c.borrower.full_name}
                        </span>
                        <span
                          className={`text-[11px] px-2 py-0.5 rounded-full font-semibold ${
                            c.priority_band === "HIGH"
                              ? "bg-rose-500/15 text-rose-400"
                              : "bg-amber-500/15 text-amber-400"
                          }`}
                        >
                          Score {c.priority_score}
                        </span>
                      </div>
                      <div className="text-xs text-slate-400 flex justify-between">
                        <span>
                          {c.loan.lender_loan_ref} · {c.loan.dpd} DPD
                        </span>
                        <span className="font-semibold text-slate-200">
                          ₹
                          {Number(c.loan.overdue_amount).toLocaleString(
                            "en-IN",
                          )}
                        </span>
                      </div>
                      <div className="flex items-center justify-between text-[11px] pt-1.5 border-t border-slate-800/80 text-slate-400">
                        <span>
                          PIN {c.borrower.pin_code} · Lang:{" "}
                          {c.borrower.preferred_language.toUpperCase()}
                        </span>
                        <span className="text-emerald-400 font-medium">
                          {c.state}
                        </span>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          <div className="lg:col-span-7 space-y-4">
            {!selectedCase ? (
              <div className="bg-slate-900 border border-slate-800 rounded-xl p-12 text-center text-slate-500 text-sm">
                Select a borrower case from the worklist to execute field
                actions.
              </div>
            ) : (
              <>
                <div className="bg-slate-900 border border-slate-800 rounded-xl p-5 space-y-3">
                  <div className="flex justify-between items-start">
                    <div>
                      <h2 className="text-lg font-bold">
                        {selectedCase.borrower.full_name}
                      </h2>
                      <p className="text-xs text-slate-400">
                        {selectedCase.loan.lender_loan_ref} ·{" "}
                        {selectedCase.loan.product_type} · PIN{" "}
                        {selectedCase.borrower.pin_code}
                      </p>
                    </div>
                    <a
                      href={`tel:${selectedCase.borrower.phone}`}
                      className="px-3 py-2 bg-emerald-500/15 hover:bg-emerald-500/25 text-emerald-400 rounded-lg border border-emerald-500/30 flex items-center gap-1.5 text-xs font-medium"
                    >
                      <Phone className="w-3.5 h-3.5" />{" "}
                      {selectedCase.borrower.phone}
                    </a>
                  </div>

                  <div className="grid grid-cols-3 gap-4 pt-3 border-t border-slate-800 text-xs">
                    <div>
                      <span className="text-slate-500 block text-[11px]">
                        Overdue Balance
                      </span>
                      <span className="text-base font-bold text-rose-400">
                        ₹
                        {Number(
                          selectedCase.loan.overdue_amount,
                        ).toLocaleString("en-IN")}
                      </span>
                    </div>
                    <div>
                      <span className="text-slate-500 block text-[11px]">
                        Days Past Due
                      </span>
                      <span className="text-base font-bold">
                        {selectedCase.loan.dpd} days
                      </span>
                    </div>
                    <div>
                      <span className="text-slate-500 block text-[11px]">
                        Case Status
                      </span>
                      <span className="text-base font-bold text-emerald-400">
                        {selectedCase.state}
                      </span>
                    </div>
                  </div>
                </div>

                <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                  {/* 1. GPS Check-In & Safety SOS */}
                  <div className="bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
                    <div className="flex items-center justify-between">
                      <h3 className="text-xs font-bold uppercase text-slate-300 flex items-center gap-1.5">
                        <MapPin className="w-3.5 h-3.5 text-emerald-400" />{" "}
                        Visit Check-In & Safety
                      </h3>
                      <button
                        type="button"
                        onClick={() => handleCheckIn(true)}
                        className="px-2.5 py-1 bg-rose-600 hover:bg-rose-500 text-white text-[11px] font-bold rounded flex items-center gap-1"
                      >
                        <ShieldAlert className="w-3 h-3" /> SOS PANIC
                      </button>
                    </div>

                    <select
                      value={visitOutcome}
                      onChange={(e) => setVisitOutcome(e.target.value)}
                      className="w-full px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                    >
                      <option value="MET_BORROWER">Met Borrower</option>
                      <option value="DOOR_LOCKED">
                        Door Locked / Unavailable
                      </option>
                      <option value="REFUSED_TO_PAY">Refused to Pay</option>
                      <option value="DISPUTE_RAISED">
                        Balance / Loan Disputed (Hold)
                      </option>
                      <option value="HARDSHIP_REPORTED">
                        Medical / Financial Hardship (Hold)
                      </option>
                    </select>

                    <button
                      type="button"
                      onClick={() => handleCheckIn(false)}
                      className="w-full py-2.5 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-xs font-semibold"
                    >
                      Capture GPS & Log Visit
                    </button>

                    {gps && (
                      <p className="text-[11px] text-slate-400">
                        GPS Status:{" "}
                        <span className="text-emerald-400 font-semibold">
                          {gps.gps_status}
                        </span>
                        {gps.latitude &&
                          ` (${gps.latitude}, ${gps.longitude} ±${gps.accuracy_meters}m)`}
                      </p>
                    )}
                  </div>

                  {/* 2. Multilingual Voice & Text Note Capture */}
                  <div className="bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-3">
                    <div className="flex items-center justify-between">
                      <h3 className="text-xs font-bold uppercase text-slate-300">
                        Borrower Statement
                      </h3>
                      <select
                        value={noteLang}
                        onChange={(e) => setNoteLang(e.target.value)}
                        className="bg-slate-950 border border-slate-800 rounded px-2 py-1 text-[11px]"
                      >
                        <option value="hi">Hindi (हिंदी)</option>
                        <option value="mr">Marathi (मराठी)</option>
                        <option value="en">English</option>
                      </select>
                    </div>

                    {effectiveOnline && (
                      <div>
                        {!isRecording ? (
                          <button
                            type="button"
                            onClick={startVoiceRecording}
                            className="w-full py-2 bg-slate-800 hover:bg-slate-700 border border-slate-700 rounded-lg text-xs flex items-center justify-center gap-1.5"
                          >
                            <Mic className="w-3.5 h-3.5 text-rose-400" /> Record
                            Voice Note
                          </button>
                        ) : (
                          <button
                            type="button"
                            onClick={stopVoiceRecording}
                            className="w-full py-2 bg-rose-600 text-white rounded-lg text-xs flex items-center justify-center gap-1.5 animate-pulse"
                          >
                            <Square className="w-3.5 h-3.5" /> Stop & Transcribe
                          </button>
                        )}
                      </div>
                    )}

                    <form onSubmit={handleSaveNote} className="space-y-2">
                      <textarea
                        rows={2}
                        placeholder="Type borrower's exact words..."
                        value={noteText}
                        onChange={(e) => setNoteText(e.target.value)}
                        className="w-full p-2.5 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                      />
                      <button
                        type="submit"
                        className="w-full py-2 bg-slate-800 hover:bg-slate-700 text-slate-200 rounded-lg text-xs font-medium flex items-center justify-center gap-1.5"
                      >
                        <Send className="w-3.5 h-3.5" /> Save Approved Statement
                      </button>
                    </form>

                    {voiceResult && (
                      <div className="p-2.5 bg-slate-950 border border-slate-800 rounded-lg text-[11px] space-y-1">
                        <p className="text-slate-300">
                          “{voiceResult.transcript}”
                        </p>
                        <p className="text-emerald-400">
                          Signal: {voiceResult.intelligence?.sentiment_label} ·{" "}
                          {voiceResult.intelligence?.reason_category}
                        </p>
                      </div>
                    )}
                  </div>

                  {/* 3. Borrower Grievance Hold */}
                  <form
                    onSubmit={handleLogGrievance}
                    className="md:col-span-2 bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-2.5"
                  >
                    <h3 className="text-xs font-bold uppercase text-slate-300">
                      Log Borrower Grievance · Places Case on Human Review Hold
                    </h3>
                    <select
                      value={grievanceCategory}
                      onChange={(e) => setGrievanceCategory(e.target.value)}
                      className="w-full px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                    >
                      <option value="WRONG_BALANCE">Wrong balance</option>
                      <option value="HARASSMENT_OR_COERCION">
                        Harassment or coercion
                      </option>
                      <option value="QUIET_HOUR_VIOLATION">
                        Quiet-hour violation
                      </option>
                      <option value="UNAUTHORIZED_CONTACT">
                        Unauthorized contact
                      </option>
                    </select>
                    <textarea
                      required
                      rows={3}
                      value={grievanceDesc}
                      onChange={(e) => setGrievanceDesc(e.target.value)}
                      placeholder="Describe the borrower's complaint..."
                      className="w-full px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                    />
                    <button
                      type="submit"
                      disabled={!effectiveOnline}
                      className="w-full py-2 bg-rose-700 hover:bg-rose-600 disabled:opacity-50 disabled:cursor-not-allowed text-white rounded-lg text-xs font-semibold"
                    >
                      {effectiveOnline
                        ? "Log Grievance & Place Hold"
                        : "Connect to Log Grievance"}
                    </button>
                  </form>

                  {/* 4. Promise-to-Pay (PTP) */}
                  {effectiveOnline && (
                    <form
                      onSubmit={handleCreatePtp}
                      className="bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-2.5"
                    >
                      <h3 className="text-xs font-bold uppercase text-slate-300 flex items-center gap-1.5">
                        <CalendarCheck className="w-3.5 h-3.5 text-amber-400" />{" "}
                        Log Promise-to-Pay (PTP)
                      </h3>
                      <div className="grid grid-cols-2 gap-2">
                        <input
                          type="number"
                          required
                          placeholder="Amount (₹)"
                          value={ptpAmount}
                          onChange={(e) => setPtpAmount(e.target.value)}
                          className="px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                        />
                        <input
                          type="date"
                          required
                          value={ptpDate}
                          onChange={(e) => setPtpDate(e.target.value)}
                          className="px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                        />
                      </div>
                      <button
                        type="submit"
                        className="w-full py-2 bg-amber-600 hover:bg-amber-500 text-white rounded-lg text-xs font-semibold"
                      >
                        Confirm PTP Commitment
                      </button>
                    </form>
                  )}

                  {/* 5. On-Spot Cash Collection with 6-Digit Borrower OTP */}
                  {effectiveOnline && (
                    <div className="bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-2.5">
                      <h3 className="text-xs font-bold uppercase text-slate-300 flex items-center gap-1.5">
                        <Banknote className="w-3.5 h-3.5 text-emerald-400" />{" "}
                        Spot-Cash Handover (6-Digit OTP)
                      </h3>
                      {!spotIntent ? (
                        <div className="flex gap-2">
                          <input
                            type="number"
                            placeholder="Cash Amount (₹)"
                            value={spotCashAmount}
                            onChange={(e) => setSpotCashAmount(e.target.value)}
                            className="flex-1 px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                          />
                          <button
                            type="button"
                            onClick={handleInitiateSpotCash}
                            className="px-3 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-xs font-semibold"
                          >
                            Send OTP
                          </button>
                        </div>
                      ) : (
                        <div className="flex gap-2">
                          <input
                            type="text"
                            maxLength={6}
                            placeholder="6-Digit OTP"
                            value={spotOtpInput}
                            onChange={(e) => setSpotOtpInput(e.target.value)}
                            className="flex-1 px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs font-mono"
                          />
                          <button
                            type="button"
                            onClick={handleConfirmSpotCashOtp}
                            className="px-3 py-2 bg-emerald-600 hover:bg-emerald-500 text-white rounded-lg text-xs font-semibold"
                          >
                            Verify OTP
                          </button>
                        </div>
                      )}
                    </div>
                  )}

                  {/* 6. Request Settlement / Waiver Offer */}
                  {effectiveOnline && (
                    <form
                      onSubmit={handleRequestSettlement}
                      className="md:col-span-2 bg-slate-900 border border-slate-800 rounded-xl p-4 space-y-2.5"
                    >
                      <h3 className="text-xs font-bold uppercase text-slate-300 flex items-center gap-1.5">
                        <Scale className="w-3.5 h-3.5 text-amber-400" /> Request
                        One-Time Settlement / Waiver Approval
                      </h3>
                      <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                        <input
                          type="number"
                          required
                          placeholder="Proposed Settlement (₹)"
                          value={settleAmount}
                          onChange={(e) => setSettleAmount(e.target.value)}
                          className="px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                        />
                        <input
                          type="text"
                          required
                          placeholder="Hardship / justification reason..."
                          value={settleReason}
                          onChange={(e) => setSettleReason(e.target.value)}
                          className="sm:col-span-2 px-3 py-2 bg-slate-950 border border-slate-800 rounded-lg text-xs"
                        />
                      </div>
                      <button
                        type="submit"
                        className="w-full py-2 bg-slate-800 hover:bg-slate-700 border border-slate-700 text-slate-200 rounded-lg text-xs font-semibold"
                      >
                        Submit Settlement Offer to Manager Queue
                      </button>
                    </form>
                  )}
                </div>
              </>
            )}
          </div>
        </div>
      </main>
    </div>
  );
}
