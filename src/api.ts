import { callable } from "@decky/api";

export interface Source {
  id: string;
  name: string;
  host: string;
  port: number;
}

export interface Health {
  responding: boolean;
  checked_at: number;
  last_response: number | null;
}

export interface State {
  settings: {
    enabled: boolean;
    listen_host: string;
    listen_port: number;
    default_source: string | null;
    sources: Source[];
  };
  active: string | null;
  listening: boolean;
  upstream: [string, number] | null;
  last_response: number | null;
  health: Record<string, Health | undefined>;
  error: string | null;
  settings_error: boolean;
  service_error: string | null;
  service_busy: boolean;
  can_restore: boolean;
}

export type ServiceInspection =
  | { kind: "free" }
  | { kind: "manual" | "recovery"; message: string }
  | { kind: "migrated"; unit: string; port: number }
  | { kind: "confirm"; unit: string; old_port: number; port: number; token: string; sets_default: boolean };

export type Reply<T = null> =
  | { ok: true; state: State; data: T }
  | { ok: false; state: State; error: string };

export const api = {
  state: callable<[], State>("get_state"),
  enable: callable<[enabled: boolean], Reply>("set_enabled"),
  select: callable<[id: string], Reply>("select_source"),
  setDefault: callable<[id: string], Reply>("set_default"),
  save: callable<[id: string | null, name: string, host: string, port: number], Reply>("save_source"),
  remove: callable<[id: string, disableIfDefault: boolean], Reply>("remove_source"),
  test: callable<[id: string], Reply>("test_source"),
  inspect: callable<[], Reply<ServiceInspection>>("inspect_service"),
  migrate: callable<[token: string], Reply>("migrate_service"),
  restore: callable<[], Reply>("restore_service"),
};
