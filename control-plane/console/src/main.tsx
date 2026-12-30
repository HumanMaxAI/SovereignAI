import { lazy, Suspense, useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { App, Button, ConfigProvider, Form, Input, Alert } from "antd";
import zh from "antd/locale/zh_CN";
import {
  Layers,
  KeyRound,
  Building2,
  ArrowRight,
  ShieldCheck,
} from "lucide-react";
import { client, type Snapshot } from "./model";
const Console = lazy(() => import("./Console"));
import "./style.css";

function Root() {
  const [session, set] = useState<{ key: string; data: Snapshot }>();
  const [busy, wait] = useState(false),
    [error, fail] = useState(false);
  useEffect(() => {
    if (!session) return;
    let timer: number;
    const logout = () => set(undefined);
    const { expires, now } = session.data;
    const expiry = expires
      ? window.setTimeout(logout, (expires - now) * 1000)
      : undefined;
    const renew = () => {
      clearTimeout(timer);
      timer = window.setTimeout(logout, 900000);
    };
    renew();
    window.addEventListener("pagehide", logout);
    window.addEventListener("pointerdown", renew);
    window.addEventListener("keydown", renew);
    return () => {
      clearTimeout(timer);
      clearTimeout(expiry);
      window.removeEventListener("pagehide", logout);
      window.removeEventListener("pointerdown", renew);
      window.removeEventListener("keydown", renew);
    };
  }, [session]);
  if (session)
    return (
      <App>
        <Suspense fallback={<p>正在加载工作台…</p>}>
          <Console
            initial={session.data}
            api={client(session.key)}
            logout={() => set(undefined)}
          />
        </Suspense>
      </App>
    );
  return (
    <div className="login">
      <section>
        <div className="brand">
          <Layers /> SovereignAI
        </div>
        <div className="planes">
          {[2, 1, 0].map((i) => (
            <span key={i} style={{ top: i * 52 }}>
              {i === 0 && <ShieldCheck size={86} />}
            </span>
          ))}
        </div>
        <h1>可信委托，逐步可查</h1>
        <p>身份管理　 /　 策略控制　 /　 审计追踪</p>
      </section>
      <Form
        layout="vertical"
        autoComplete="off"
        onFinish={async ({ tenant, key }) => {
          wait(true);
          fail(false);
          try {
            set({
              key,
              data: await client(key)<Snapshot>("console", { tenant }),
            });
          } catch {
            fail(true);
          } finally {
            wait(false);
          }
        }}
      >
        <small>L3　/　CONTROL PLANE</small>
        <h1>登录管理后台</h1>
        <p>使用租户 ID 和对应角色的访问凭据登录。</p>
        <Form.Item
          label="租户 ID"
          name="tenant"
          rules={[
            {
              required: true,
              pattern: /^[a-zA-Z0-9_-]{1,64}$/,
              message: "请输入有效的租户 ID",
            },
          ]}
        >
          <Input
            size="large"
            prefix={<Building2 size={17} />}
            placeholder="租户 ID"
          />
        </Form.Item>
        <Form.Item
          label="访问凭据"
          name="key"
          rules={[{ required: true, message: "请输入凭据" }]}
        >
          <Input
            type="password"
            autoComplete="off"
            size="large"
            prefix={<KeyRound size={17} />}
            placeholder="Bearer Token"
          />
        </Form.Item>
        {error && (
          <Alert type="error" title="登录失败，请检查凭据、租户和服务状态" />
        )}
        <Button
          block
          size="large"
          type="primary"
          htmlType="submit"
          loading={busy}
        >
          登录 <ArrowRight size={18} />
        </Button>
        <p>刷新页面或闲置 15 分钟后自动退出。</p>
      </Form>
    </div>
  );
}
createRoot(document.getElementById("root")!).render(
  <ConfigProvider
    locale={zh}
    theme={{
      token: {
        colorPrimary: "#007f74",
        borderRadius: 8,
        colorText: "#182840",
        fontFamily:
          'Inter, -apple-system, BlinkMacSystemFont, "PingFang SC", sans-serif',
      },
      components: {
        Table: {
          headerBg: "#f7f9fc",
          headerColor: "#65758a",
          headerSplitColor: "transparent",
          cellPaddingBlock: 13,
        },
      },
    }}
  >
    <Root />
  </ConfigProvider>,
);
