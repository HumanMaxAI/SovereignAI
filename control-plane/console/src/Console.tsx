import { useState } from "react";
import {
  App,
  Button,
  Drawer,
  Input,
  Modal,
  Popconfirm,
  Table,
  Typography,
  Space,
} from "antd";
import {
  Layers,
  LayoutDashboard,
  Users,
  GitFork,
  ClipboardCheck,
  ShieldCheck,
  ScrollText,
  TicketCheck,
  RefreshCw,
  LogOut,
  Plus,
  Search,
  Building2,
} from "lucide-react";
import {
  date,
  roles,
  status,
  type Api,
  type Snapshot,
  type EventRow,
} from "./model";
import Overview, { Badge, Events } from "./Overview";
import Editor, { names } from "./Editor";

const icons = {
  运行总览: LayoutDashboard,
  身份管理: Users,
  工单管理: TicketCheck,
  任务委托: GitFork,
  策略管理: ShieldCheck,
  审批中心: ClipboardCheck,
  审计日志: ScrollText,
};
const create: Record<string, string> = {
  身份管理: "issue",
  工单管理: "ticket",
  任务委托: "delegate",
  策略管理: "publish",
};
const compact = (v: string) => (
  <Typography.Text copyable={{ text: v }} title={v}>
    {v.slice(0, 10)}
  </Typography.Text>
);
export default function Console({
  api,
  initial,
  logout,
}: {
  api: Api;
  initial: Snapshot;
  logout: () => void;
}) {
  const [s, set] = useState(initial);
  const { tenant, role } = s,
    admin = role === "admin",
    user = role === "user";
  const tabs = Object.entries(icons).filter(
    ([k]) =>
      admin || (user ? ["工单管理", "任务委托"].includes(k) : k === "审批中心"),
  );
  const [page, navigate] = useState(tabs[0][0]),
    [search, query] = useState(""),
    [busy, wait] = useState(false);
  const [editor, edit] = useState<{ op: string; id?: string }>(),
    [token, show] = useState("");
  const [detail, view] = useState<{ title: string; value: object }>();
  const { message } = App.useApp();
  function go(tab: string) {
    navigate(tab);
    query("");
  }
  const action = (user ? page === "任务委托" : admin && page !== "任务委托")
    ? create[page]
    : undefined;
  function filter<T extends object>(items: T[]) {
    return items.filter((x) =>
      JSON.stringify(x).toLowerCase().includes(search.trim().toLowerCase()),
    );
  }
  async function refresh() {
    wait(true);
    try {
      set(await api<Snapshot>("console", { tenant }));
    } catch {
      message.error("无法刷新，请重新登录");
      logout();
    } finally {
      wait(false);
    }
  }
  async function submit(op: string, body: object) {
    const result = await api<{ token?: string }>(
      op,
      ["delegate", "review", "revoke"].includes(op)
        ? body
        : { ...body, tenant },
    );
    edit(undefined);
    if (result.token) show(result.token);
    else message.success("操作成功");
    await refresh();
  }
  function confirm(
    label: string,
    title: string,
    op: string,
    body: object,
    danger = false,
  ) {
    return (
      <Popconfirm
        title={title}
        onConfirm={async () => {
          try {
            await submit(op, body);
          } catch (e) {
            message.error((e as Error).message);
          }
        }}
      >
        <Button type="link" danger={danger}>
          {label}
        </Button>
      </Popconfirm>
    );
  }
  async function timeline(task: string) {
    try {
      let after: number | null = 0;
      const events: object[] = [];
      do {
        const res: { events: object[]; next_after: number | null } = await api(
          "timeline",
          { tenant, task, after },
        );
        events.push(...res.events);
        after = res.next_after;
      } while (after !== null);
      view({ title: "任务时间线", value: events });
    } catch {
      message.error("无法读取时间线");
    }
  }
  const open = (row: EventRow) =>
    view({ title: "事件详情 #" + row.seq, value: row });
  const props = {
    scroll: { x: 800 },
    pagination: { pageSize: 10, showSizeChanger: false },
    rowKey: "id",
  };
  const content = () => {
    switch (page) {
      case "身份管理":
        return (
          <Table
            {...props}
            dataSource={filter(s.identities!)}
            columns={[
              { title: "身份 ID", dataIndex: "id" },
              { title: "角色", render: (_, r) => roles[r.role] },
              { title: "Key Alias", render: (_, r) => r.alias || "—" },
              { title: "到期时间", render: (_, r) => date(r.expires) },
              {
                title: "凭据状态",
                render: (_, r) => (
                  <Badge
                    value={
                      r.disabled
                        ? "disabled"
                        : r.expires <= s.now
                          ? "expired"
                          : "active"
                    }
                  />
                ),
              },
              {
                title: "操作",
                render: (_, r) =>
                  !r.disabled && (
                    <>
                      {confirm(
                        "轮换",
                        "旧凭据将立即失效，新凭据有效期 1 小时。",
                        "rotate",
                        { id: r.id },
                      )}
                      {r.role === "agent" && s.linked && (
                        <Button
                          type="link"
                          onClick={() => edit({ op: "rebind", id: r.id })}
                        >
                          重绑
                        </Button>
                      )}
                      {confirm(
                        "停用",
                        "确认停用 " + r.id + "？此操作不可恢复。",
                        "disable",
                        { id: r.id },
                        true,
                      )}
                    </>
                  ),
              },
            ]}
          />
        );
      case "工单管理":
        return (
          <Table
            {...props}
            dataSource={filter(s.tickets!)}
            columns={[
              { title: "工单 ID", dataIndex: "id" },
              { title: "委托人", dataIndex: "owner" },
              { title: "余额（分）", dataIndex: "balance" },
            ]}
          />
        );
      case "任务委托":
        return (
          <Table
            {...props}
            dataSource={filter(s.tasks!)}
            columns={[
              { title: "任务 ID", render: (_, r) => compact(r.id) },
              {
                title: "父任务",
                render: (_, r) => (r.parent ? compact(r.parent) : "—"),
              },
              { title: "工单", dataIndex: "ticket" },
              { title: "委托人", dataIndex: "owner" },
              { title: "执行 Agent", dataIndex: "agent" },
              { title: "上限（分）", dataIndex: "ceiling" },
              { title: "策略", render: (_, r) => "v" + r.revision },
              {
                title: "期限状态",
                render: (_, r) => <Badge value={status(r, s)} />,
              },
              {
                title: "操作",
                render: (_, r) => (
                  <>
                    <Button
                      type="link"
                      onClick={() => view({ title: "任务详情", value: r })}
                    >
                      详情
                    </Button>
                    {admin ? (
                      <Button type="link" onClick={() => timeline(r.id)}>
                        时间线
                      </Button>
                    ) : (
                      status(r, s) === "active" &&
                      confirm(
                        "撤销",
                        "同时撤销全部下级任务？",
                        "revoke",
                        { task: r.id },
                        true,
                      )
                    )}
                  </>
                ),
              },
            ]}
          />
        );
      case "策略管理":
        return (
          <Table
            {...props}
            rowKey="revision"
            dataSource={filter(s.policies!)}
            columns={[
              {
                title: "策略版本",
                render: (_, r) =>
                  "v" +
                  r.revision +
                  (s.revision === r.revision ? " · 当前" : ""),
              },
              {
                title: "策略开关",
                render: (_, r) => (r.enabled ? "启用" : "关闭"),
              },
              { title: "退款上限（分）", dataIndex: "ceiling" },
              { title: "授权资源", render: (_, r) => r.resources.length },
              {
                title: "转委托名单",
                render: (_, r) => r.delegates.join(", ") || "—",
              },
              {
                title: "操作",
                render: (_, r) => (
                  <Button
                    type="link"
                    onClick={() =>
                      view({ title: "策略 v" + r.revision, value: r })
                    }
                  >
                    查看规则
                  </Button>
                ),
              },
            ]}
          />
        );
      case "审批中心":
        return (
          <Table
            {...props}
            dataSource={filter(s.actions!)}
            columns={[
              { title: "申请 ID", render: (_, r) => compact(r.id) },
              { title: "工单", dataIndex: "ticket" },
              { title: "委托人", dataIndex: "owner" },
              { title: "Agent", dataIndex: "agent" },
              { title: "退款（分）", dataIndex: "amount" },
              { title: "到期时间", render: (_, r) => date(r.expires) },
              { title: "状态", render: (_, r) => <Badge value={r.state} /> },
              {
                title: admin ? "审批人" : "操作",
                render: (_, r) =>
                  admin ? (
                    r.reviewer || "—"
                  ) : (
                    <>
                      {[true, false].map((approve) => (
                        <span key={String(approve)}>
                          {confirm(
                            approve ? "通过" : "拒绝",
                            (approve ? "批准" : "拒绝") +
                              r.ticket +
                              " 退款 " +
                              r.amount +
                              " 分？",
                            "review",
                            { action: r.id, approve },
                            !approve,
                          )}
                        </span>
                      ))}
                    </>
                  ),
              },
            ]}
          />
        );
      case "审计日志":
        return <Events rows={filter(s.events!)} open={open} />;
    }
  };
  return (
    <div className="shell">
      <aside>
        <div className="brand">
          <Layers /> SovereignAI
        </div>
        <small>治理工作台</small>
        <nav>
          {tabs.map(([name, Icon]) => (
            <button
              key={name}
              className={page === name ? "current" : ""}
              onClick={() => go(name)}
            >
              <Icon size={18} />
              {name}
            </button>
          ))}
        </nav>
        <footer>
          <Building2 size={18} />
          <div>
            当前租户<b>{tenant}</b>
          </div>
        </footer>
      </aside>
      <main>
        <header>
          <span>
            L3 管理后台　 /　 <b>{page}</b>
          </span>
          <Space>
            <Button
              aria-label="刷新"
              type="text"
              loading={busy}
              icon={<RefreshCw size={16} />}
              onClick={refresh}
            />
            <span className="avatar">{s.id[0].toUpperCase()}</span>
            {roles[role]}
            <Button
              type="text"
              aria-label="退出登录"
              icon={<LogOut size={17} />}
              onClick={logout}
            />
          </Space>
        </header>
        <section>
          <div className="heading">
            <div>
              <h1>{page}</h1>
              <span>
                {tenant}　·　{date(s.now)} 更新
                {page === "审计日志" ? "　·　最近 500 条" : ""}
                {page === "审批中心" && admin ? "　·　管理员只读" : ""}
              </span>
            </div>
            {action && (
              <Button
                type="primary"
                icon={<Plus size={16} />}
                onClick={() => edit({ op: action })}
              >
                {names[action]}
              </Button>
            )}
          </div>
          {page === "运行总览" ? (
            <Overview data={s} go={go} open={open} />
          ) : (
            <article>
              <Input
                prefix={<Search size={16} />}
                style={{ maxWidth: 320, marginBottom: 18 }}
                allowClear
                placeholder="搜索当前列表"
                value={search}
                onChange={(e) => query(e.target.value)}
              />
              {content()}
            </article>
          )}
        </section>
      </main>
      <Drawer
        title={editor ? names[editor.op] : detail?.title}
        open={!!editor || !!detail}
        size={490}
        destroyOnHidden
        onClose={() => {
          edit(undefined);
          view(undefined);
        }}
      >
        {editor && (
          <Editor
            {...editor}
            s={s}
            api={api}
            submit={(v) => submit(editor.op, v)}
          />
        )}
        {detail && (
          <>
            <pre>{JSON.stringify(detail.value, null, 2)}</pre>
            {"task" in detail.value &&
              typeof detail.value.task === "string" && (
                <Button
                  onClick={() => timeline((detail.value as EventRow).task!)}
                >
                  任务时间线
                </Button>
              )}
          </>
        )}
      </Drawer>
      <Modal
        title="请立即保存新凭据"
        open={!!token}
        onCancel={() => show("")}
        onOk={() => show("")}
        cancelButtonProps={{ style: { display: "none" } }}
        okText="已保存"
        destroyOnHidden
      >
        <p>关闭后无法再次查看。</p>
        <Input.Password readOnly autoComplete="off" value={token} />
      </Modal>
    </div>
  );
}
