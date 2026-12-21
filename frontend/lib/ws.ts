export type AgentSnap = {
  agent_id: string;
  display_name: string;
  provider: string;
  model: string;
  balance: number;
  alive: boolean;
  spouse: string | null;
  allies: string[];
  enemies: string[];
  sprite: string;
  consecutive_errors: number;
  last_error: string | null;
  decision_paused?: boolean;
  trust_score: number;
  steal_count: number;
  inventory: Record<string, number>;
  specialty: string;
  venue?: string;
  invested: number;
  bank_principal?: number;
  rest_bonus: boolean;
  will_target: string | null;
};

export type ThoughtSnap = {
  turn: number;
  event_id?: number | null;
  tick?: number | null;
  agent_id: string;
  monologue: string;
  public_message: string;
  action: string;
  arguments: Record<string, unknown>;
  outcome: string;
};

export type BalanceVisibility = "public" | "fuzzy" | "hidden";
export type ClockMode = "rounds" | "self_paced";

export type WorldSnapshot = {
  session_id?: string;
  turn: number;
  clock_mode?: ClockMode;
  bank_buyouts?: boolean;
  tick?: number | null;
  agents: AgentSnap[];
  recent_thoughts: ThoughtSnap[];
  balance_visibility?: BalanceVisibility;
};

export type PausedEvent = {
  event: "simulation_paused";
  turn: number;
  agent_id?: string;
  reason: string;
  remaining_turns?: number;
  snapshot: WorldSnapshot;
};

export const ORACLE_HTTP =
  process.env.NEXT_PUBLIC_ORACLE_HTTP || "http://localhost:8000";

// Base WS origin (no path). Tolerates a legacy "ws://host/ws" env value.
const ORACLE_WS_BASE = (
  process.env.NEXT_PUBLIC_ORACLE_WS || "ws://localhost:8000"
).replace(/\/ws\/?$/, "");

/** Create a fresh, empty simulation session. Returns its id. */
export async function createSession(): Promise<string> {
  const r = await fetch(`${ORACLE_HTTP}/sessions`, { method: "POST" });
  const data = await r.json();
  return data.session_id as string;
}

export function connectOracle(
  sessionId: string,
  onSnapshot: (snap: WorldSnapshot) => void,
  onPaused?: (evt: PausedEvent) => void,
): () => void {
  const wsUrl = `${ORACLE_WS_BASE}/ws/${sessionId}`;

  let ws: WebSocket | null = null;
  let closed = false;
  let reconnectTimer: ReturnType<typeof setTimeout> | undefined;

  const refreshSnapshot = async () => {
    try {
      const response = await fetch(`${ORACLE_HTTP}/sessions/${sessionId}/state`);
      if (!response.ok) return;
      const snapshot: WorldSnapshot = await response.json();
      if (!closed) onSnapshot(snapshot);
    } catch {
      // The next connection attempt can recover from a temporary outage.
    }
  };

  void refreshSnapshot();

  const open = () => {
    if (closed) return;
    ws = new WebSocket(wsUrl);
    ws.onmessage = (ev) => {
      try {
        const msg = JSON.parse(ev.data);
        if (msg.event === "simulation_paused" && onPaused) {
          onPaused(msg as PausedEvent);
        }
        if (msg.snapshot) onSnapshot(msg.snapshot as WorldSnapshot);
      } catch {
        /* ignore malformed frame */
      }
    };
    ws.onerror = () => {};
    ws.onclose = () => {
      if (closed) return;
      reconnectTimer = setTimeout(() => {
        void refreshSnapshot();
        open();
      }, 1500);
    };
  };
  open();

  return () => {
    closed = true;
    clearTimeout(reconnectTimer);
    ws?.close();
  };
}
