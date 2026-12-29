import { Button, Empty, Table, Tooltip } from "antd";
import {
  ArrowRight,
  Bot,
  GitFork,
  ClipboardCheck,
  ShieldCheck,
} from "lucide-react";
import { date, status, type EventRow, type Snapshot } from "./model";
const labels: Record<string, string> = {
  allowed: "已允许",
  pending: "待审批",
  approval_required: "需审批",
  approved: "已通过",
  rejected: "已拒绝",
  executed: "已执行",
  inactive: "已失效",
  active: "有效",
  revoked: "已撤销",
  expired: "已过期",
  disabled: "已停用",
};
const ops: Record<string, string> = {
  issue: "签发凭据",
  disable: "停用身份",
  rotate: "轮换凭据",
  rebind: "重新绑定",
  ticket: "创建工单",
  publish: "发布策略",
  delegate: "委托任务",
  subdelegate: "转委托",
  review: "审批退款",
  propose: "申请退款",
  execute: "执行退款",
  read: "读取工单",
  invoke: "调用资源",
  revoke: "撤销委托",
};
export function Badge({ value }: { value: string }) {
  return (
    <Tooltip title={value}>
      <span className={"badge " + (labels[value] ? value : "blocked")}>
        {labels[value] || "已拦截"}
      </span>
    </Tooltip>
  );
}
export function Events({
  rows,
  open,
  compact = false,
}: {
  rows: EventRow[];
  open: (r: EventRow) => void;
  compact?: boolean;
}) {
  return (
    <Table
      rowKey="seq"
      dataSource={rows}
      scroll={{ x: 700 }}
      pagination={compact ? false : { pageSize: 10, showSizeChanger: false }}
      columns={[
        { title: "时间", render: (_, r) => date(r.ts) },
        { title: "操作人", dataIndex: "actor" },
        { title: "操作", render: (_, r) => ops[r.op] || r.op },
        {
          title: "关联对象",
          render: (_, r) => r.target || r.task?.slice(0, 10) || "—",
        },
        { title: "结果", render: (_, r) => <Badge value={r.outcome} /> },
        {
          title: "",
          render: (_, r) => (
            <Button type="link" onClick={() => open(r)}>
              详情
            </Button>
          ),
        },
      ]}
    />
  );
}
export default function Overview({
  data: s,
  go,
  open,
}: {
  data: Snapshot;
  go: (v: string) => void;
  open: (r: EventRow) => void;
}) {
  const ids = s.identities!,
    tasks = s.tasks!,
    actions = s.actions!,
    events = s.events!,
    policy = s.policies![0];
  const pending = actions.filter((x) => x.state === "pending");
  const metrics = [
    {
      label: "注册 Agent",
      value: ids.filter((i) => i.role === "agent").length,
      icon: Bot,
      sub: ids.length + " 个租户身份",
    },
    {
      label: "有效委托",
      value: tasks.filter((t) => status(t, s) === "active").length,
      icon: GitFork,
      sub: "共 " + tasks.length + " 个任务",
    },
    {
      label: "待审批",
      value: pending.length,
      icon: ClipboardCheck,
      sub: "共 " + actions.length + " 笔申请",
    },
    {
      label: "当前策略",
      value: policy ? "v" + s.revision : "—",
      icon: ShieldCheck,
      sub: policy
        ? (policy.enabled ? "已启用" : "已停用") +
          " · " +
          policy.resources.length +
          " 个资源"
        : "尚未发布",
    },
  ];
  const groups = [
    ["待审批", "#ffb348"],
    ["已通过", "#5781ed"],
    ["已执行", "#0ead99"],
    ["已拒绝", "#f16b76"],
    ["已失效", "#cdd6e4"],
  ];
  let offset = 0;
  const slices = groups.map(([name, color], i) => {
    const count = actions.filter(
      (x) =>
        x.state ===
        ["pending", "approved", "executed", "rejected", "inactive"][i],
    ).length;
    const start = offset;
    offset += (count / (actions.length || 1)) * 100;
    return {
      name,
      color,
      count,
      arc: color + " " + start + "% " + offset + "%",
    };
  });
  return (
    <>
      <div className="metrics">
        {metrics.map(({ label, value, icon: Icon, sub }) => (
          <article key={label}>
            <span className="icon">
              <Icon size={21} />
            </span>
            {label}
            <strong>{value}</strong>
            <span>{sub}</span>
          </article>
        ))}
      </div>
      <div className="split">
        <article>
          <h3>审批分布</h3>
          <div className="chart">
            <div
              className="donut"
              style={{
                background: actions.length
                  ? "conic-gradient(" + slices.map((x) => x.arc).join(",") + ")"
                  : "#e6ebf1",
              }}
            >
              <div>
                <strong>{actions.length}</strong>全部申请
              </div>
            </div>
            <div>
              {slices.map((x) => (
                <p key={x.name}>
                  <i style={{ background: x.color }} />
                  {x.name}
                  <b>{x.count}</b>
                </p>
              ))}
            </div>
          </div>
        </article>
        <article>
          <h3>
            待审批申请
            <Button type="link" onClick={() => go("审批中心")}>
              查看全部
              <ArrowRight size={14} />
            </Button>
          </h3>
          {!pending.length && (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="暂无待审批申请"
            />
          )}
          {pending.slice(0, 3).map((r) => (
            <div className="pending" key={r.id}>
              <Bot size={19} />
              <div>
                {r.ticket}
                <span>{r.agent}</span>
              </div>
              <b>{r.amount} 分</b>
              <Badge value="pending" />
            </div>
          ))}
        </article>
      </div>
      <article>
        <h3>
          最近审计记录
          <Button type="link" onClick={() => go("审计日志")}>
            查看全部
            <ArrowRight size={14} />
          </Button>
        </h3>
        <Events rows={events.slice(0, 5)} open={open} compact />
      </article>
    </>
  );
}
