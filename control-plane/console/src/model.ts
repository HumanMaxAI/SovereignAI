export type Identity = {
  id: string;
  role: string;
  expires: number;
  disabled: number;
  alias?: string;
};
export type Ticket = { id: string; owner: string; balance: number };
export type Task = {
  id: string;
  owner: string;
  agent: string;
  ticket: string;
  ceiling: number;
  revision: number;
  expires: number;
  revoked: number;
  parent?: string;
};
export type Action = {
  id: string;
  amount: number;
  agent: string;
  ticket: string;
  task: string;
  state: string;
  owner: string;
  expires: number;
  reviewer?: string;
};
export type EventRow = {
  seq: number;
  ts: number;
  actor: string;
  op: string;
  task?: string;
  target?: string;
  outcome: string;
  revision: number;
};
export type Policy = {
  revision: number;
  ceiling: number;
  delegates: string[];
  enabled: number;
  resources: object[];
};
export type Snapshot = {
  expires?: number;
  tenant: string;
  id: string;
  role: string;
  linked: boolean;
  revision: number;
  now: number;
  actions?: Action[];
  tasks?: Task[];
  tickets?: Ticket[];
  events?: EventRow[];
  identities?: Identity[];
  policies?: Policy[];
  agents?: { id: string }[];
  delegates?: { agent: string }[];
  resources?: { agent: string; name: string }[];
};
export type Preview = {
  next_revision: number;
  invalidated: Record<string, number>;
  ceiling: { before: number | null; after: number };
  resources: object;
  delegates: object;
};
export type Api = <T>(op: string, body: object) => Promise<T>;
export const client =
  (key: string): Api =>
  async (op, body) => {
    const r = await fetch("/v1/" + op, {
      method: "POST",
      headers: {
        Authorization: "Bearer " + key,
        "Content-Type": "application/json",
      },
      credentials: "omit",
      redirect: "error",
      cache: "no-store",
      body: JSON.stringify(body),
      signal: AbortSignal.timeout(15000),
    });
    if (!r.ok) {
      const detail = (await r.json().catch(() => ({}))).detail;
      throw new Error(
        r.status === 409
          ? "策略已更新，请关闭编辑器并刷新"
          : r.status === 422
            ? "请检查字段格式与范围"
            : typeof detail === "string"
              ? detail
              : "请求失败，请检查服务状态",
      );
    }
    return r.json();
  };
export const roles: Record<string, string> = {
  admin: "管理员",
  reviewer: "审批人",
  user: "委托人",
  agent: "Agent",
};
export const date = (s: number) => new Date(s * 1000).toLocaleString("sv-SE");
export const options = (xs: string[]) =>
  xs.map((value) => ({ label: value, value }));
export const status = (t: Task, s: Snapshot) =>
  t.revoked
    ? "revoked"
    : t.revision !== s.revision
      ? "inactive"
      : t.expires <= s.now
        ? "expired"
        : "active";
