import Dexie, { Table } from "dexie";

export interface CachedCase {
  case_id: string;
  user_id: string;
  cached_at: number;
  state: string;
  priority_score: number;
  priority_band: string;
  recommended_channel: string;
  version: number;
  loan: {
    lender_loan_ref: string;
    product_type: string;
    emi_amount: number;
    overdue_amount: number;
    dpd: number;
    missed_emi_count: number;
    is_operational_default: boolean;
  };
  borrower: {
    full_name: string;
    phone: string;
    pin_code: string;
    city: string;
    preferred_language: string;
  };
}

export interface OfflineSyncEvent {
  id?: number;
  client_event_id: string;
  user_id: string;
  event_type: "VISIT" | "NOTE";
  case_id: string;
  expected_version: number;
  payload: Record<string, unknown>;
  status: "PENDING" | "CONFLICT" | "FAILED";
  error_detail?: string;
  created_at: string;
}

class RecoverIQOfflineDB extends Dexie {
  assignedCases!: Table<CachedCase, string>;
  eventQueue!: Table<OfflineSyncEvent, number>;

  constructor() {
    super("RecoverIQFieldDB_v2");
    this.version(1).stores({
      assignedCases: "case_id, user_id, priority_score, cached_at",
      eventQueue: "++id, client_event_id, user_id, case_id, status",
    });
  }
}

export const offlineDb = new RecoverIQOfflineDB();

export async function pruneStaleOrForeignCases(
  currentUserId: string,
  maxAgeMs: number,
): Promise<void> {
  const cutoff = Date.now() - maxAgeMs;
  const allCases = await offlineDb.assignedCases.toArray();
  const staleOrForeignKeys = allCases
    .filter((cachedCase) =>
      cachedCase.user_id !== currentUserId || cachedCase.cached_at < cutoff
    )
    .map((cachedCase) => cachedCase.case_id);
  if (staleOrForeignKeys.length > 0) {
    await offlineDb.assignedCases.bulkDelete(staleOrForeignKeys);
  }
}

const TWELVE_HOURS_MS = 12 * 60 * 60 * 1000;

export async function enforceOfflineCacheIsolation(
  currentUserId: string,
): Promise<void> {
  await pruneStaleOrForeignCases(currentUserId, TWELVE_HOURS_MS);
  const foreignEventKeys = await offlineDb.eventQueue
    .filter((event) => event.user_id !== currentUserId)
    .primaryKeys();
  if (foreignEventKeys.length > 0) {
    await offlineDb.eventQueue.bulkDelete(foreignEventKeys);
  }
}
