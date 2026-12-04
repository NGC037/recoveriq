import Dexie, { Table } from "dexie";

export interface CachedCase {
  case_id: string;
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

export interface OfflineQueuedEvent {
  id?: number;
  client_event_id: string;
  type: "VISIT" | "NOTE";
  case_id: string;
  expected_version: number;
  payload: Record<string, unknown>;
  created_at: string;
  sync_status: "PENDING" | "SYNCED" | "CONFLICT";
}

class RecoverIQOfflineDB extends Dexie {
  assignedCases!: Table<CachedCase, string>;
  eventQueue!: Table<OfflineQueuedEvent, number>;

  constructor() {
    super("RecoverIQFieldDB");
    this.version(1).stores({
      assignedCases: "case_id, priority_score, state",
      eventQueue: "++id, client_event_id, case_id, sync_status",
    });
  }
}

export const offlineDb = new RecoverIQOfflineDB();
