import { useState } from "react";
import {
  Alert,
  Button,
  Form,
  Input,
  InputNumber,
  Select,
  Switch,
  Popconfirm,
} from "antd";
import { options, roles, type Api, type Preview, type Snapshot } from "./model";
export const names: Record<string, string> = {
  issue: "签发凭据",
  ticket: "新建工单",
  delegate: "新建委托",
  publish: "编辑策略",
  rebind: "重新绑定",
};
export default function Editor({
  op,
  id,
  s,
  api,
  submit,
}: {
  op: string;
  id?: string;
  s: Snapshot;
  api: Api;
  submit: (body: object) => Promise<void>;
}) {
  const [form] = Form.useForm();
  const agent = Form.useWatch("agent", form),
    role = Form.useWatch("role", form);
  const [preview, set] = useState<Preview & { request: string }>(),
    [busy, wait] = useState(false),
    [error, fail] = useState("");
  const policy = s.policies?.[0],
    publishing = op === "publish";
  const required = [{ required: true, message: "此项必填" }];
  const number = (key: string, label: string, max = 100000000) => (
    <Form.Item label={label} name={key} rules={required}>
      <InputNumber
        min={key === "ttl" ? 1 : 0}
        max={max}
        precision={0}
        style={{ width: "100%" }}
      />
    </Form.Item>
  );
  const active = (r: string) =>
    s.identities
      ?.filter((x) => x.role === r && !x.disabled && x.expires > s.now)
      .map((x) => x.id) || [];
  const select = (
    key: string,
    label: string,
    items: string[],
    multi = false,
  ) => (
    <Form.Item name={key} label={label} rules={multi ? [] : required}>
      <Select
        mode={multi ? "multiple" : undefined}
        options={options(items)}
        onChange={() => {
          if (key === "agent") form.setFieldValue("resources", []);
        }}
      />
    </Form.Item>
  );
  async function send(values: Record<string, unknown>, publish = false) {
    wait(true);
    fail("");
    try {
      if (op === "rebind") values = { ...values, id };
      if (publishing) {
        const resources = JSON.parse(String(values.resources));
        if (!Array.isArray(resources)) throw Error("资源必须为 JSON 数组");
        values = {
          ...values,
          resources,
          tenant: s.tenant,
          expected_revision: s.revision,
        };
        if (!publish) {
          set({
            ...(await api<Preview>("preview", values)),
            request: JSON.stringify(values),
          });
          return;
        }
        if (preview?.request !== JSON.stringify(values))
          throw Error("策略内容已更改，请重新预览");
      }
      await submit(values);
    } catch (e) {
      fail(
        e instanceof SyntaxError ? "资源 JSON 格式错误" : (e as Error).message,
      );
    } finally {
      wait(false);
    }
  }
  return (
    <Form
      layout="vertical"
      disabled={busy}
      form={form}
      initialValues={{
        ttl: 3600,
        ceiling: policy?.ceiling ?? 0,
        delegates: publishing ? (policy?.delegates ?? []) : [],
        enabled: !!policy?.enabled,
        resources: publishing
          ? JSON.stringify(policy?.resources ?? [], null, 2)
          : [],
      }}
      onFinish={(v) => send(v)}
      onValuesChange={() => {
        set(undefined);
        fail("");
      }}
    >
      {(op === "issue" || op === "ticket") && (
        <Form.Item
          label={op === "issue" ? "身份 ID" : "工单 ID"}
          name={op === "issue" ? "id" : "ticket"}
          rules={[
            {
              required: true,
              pattern: /^[a-zA-Z0-9_-]{1,64}$/,
              message: "请输入 1–64 位字母、数字、下划线或短横线",
            },
          ]}
        >
          <Input />
        </Form.Item>
      )}
      {op === "issue" && (
        <Form.Item name="role" label="角色" rules={required}>
          <Select
            options={["agent", "user", "reviewer"].map((value) => ({
              value,
              label: roles[value],
            }))}
          />
        </Form.Item>
      )}
      {(op === "rebind" || role === "agent") && (
        <Form.Item
          label="LiteLLM Key Alias"
          name="key_alias"
          preserve={false}
          rules={s.linked || op === "rebind" ? required : []}
        >
          <Input />
        </Form.Item>
      )}
      {op === "rebind" && (
        <Alert type="warning" title={"将撤销 " + id + " 的任务并轮换凭据"} />
      )}
      {op === "ticket" && (
        <>
          {select("owner", "委托人", active("user"))}
          {number("balance", "余额（分）")}
        </>
      )}
      {op === "delegate" && (
        <>
          {select(
            "ticket",
            "工单",
            s.tickets!.map((t) => t.id),
          )}
          {select(
            "agent",
            "执行 Agent",
            s.agents!.map((a) => a.id),
          )}
          {select(
            "resources",
            "授权资源",
            s.resources!.filter((r) => r.agent === agent).map((r) => r.name),
            true,
          )}
        </>
      )}
      {publishing && (
        <Form.Item
          label={"启用策略 · 基于 v" + s.revision}
          name="enabled"
          valuePropName="checked"
        >
          <Switch />
        </Form.Item>
      )}
      {(op === "delegate" || publishing) && (
        <>
          {number("ceiling", "退款上限（分）")}
          {select(
            "delegates",
            "允许转委托给",
            publishing
              ? active("agent")
              : s.delegates!.map((r) => r.agent).filter((a) => a !== agent),
            true,
          )}
        </>
      )}
      {publishing && (
        <Form.Item
          name="resources"
          label="资源规则（JSON 数组）"
          extra="每条规则包含 name、owner、agent、server_id、tool、arguments。"
        >
          <Input.TextArea rows={5} spellCheck={false} />
        </Form.Item>
      )}
      {op !== "ticket" &&
        !publishing &&
        number("ttl", "有效期（秒）", op === "delegate" ? 3600 : 86400)}
      {error && <Alert type="error" title={error} />}
      {preview && (
        <Alert
          type="warning"
          title={"发布 v" + preview.next_revision + " 将使旧版授权失效"}
          description={
            <>
              <p>
                上限 {preview.ceiling.before ?? "—"} → {preview.ceiling.after}{" "}
                分
              </p>
              任务 {preview.invalidated.tasks}（含子任务{" "}
              {preview.invalidated.subtasks}） · 资源授权{" "}
              {preview.invalidated.resource_grants} · 待审批{" "}
              {preview.invalidated.pending} · 已通过{" "}
              {preview.invalidated.approved}
              <pre>
                {JSON.stringify(
                  { 资源: preview.resources, 转委托: preview.delegates },
                  null,
                  2,
                )}
              </pre>
            </>
          }
        />
      )}
      <Button
        htmlType="submit"
        type={preview ? "default" : "primary"}
        loading={busy}
      >
        {publishing ? "预览影响" : names[op]}
      </Button>
      {preview && (
        <Popconfirm
          title="确认发布并使旧版任务失效？"
          onConfirm={() => send(form.getFieldsValue(), true)}
        >
          <Button type="primary" disabled={busy}>
            发布策略
          </Button>
        </Popconfirm>
      )}
    </Form>
  );
}
