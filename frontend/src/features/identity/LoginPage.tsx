import { useState, type FormEvent } from "react";
import { AlertCircle, ArrowRight, Eye, EyeOff, LogIn } from "lucide-react";
import { apiPost, ApiError } from "../../shared/api";
import type { components } from "../../shared/types/api";
import type { ProvidersState } from "./useCurrentUser";

const errorMessages: Record<string, string> = {
  canceled: "您已取消授权，可以重新登录。",
  invalid_state: "登录请求已失效，请重新登录。",
  expired: "授权已过期，请重新登录。",
  oauth_failed: "未能完成授权，请重试。",
  suspended: "该账号已停用，请联系管理员。",
  session_expired: "登录已过期，请重新登录。",
};

const oauthOptions = [
  { key: "github", name: "GitHub", Icon: GitHubIcon },
  { key: "gitcode", name: "GitCode", Icon: GitCodeIcon },
];

export function LoginPage({ error, onEnter, localMode, providers, onRetry, notice }: {
  error: string | null;
  onEnter: () => void;
  localMode: boolean;
  providers: ProvidersState;
  onRetry: () => void;
  notice?: string | null;
}) {
  const [pending, setPending] = useState(false);
  const [failure, setFailure] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const message = failure || (error ? errorMessages[error] ?? "登录未完成，请重试。" : "");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending) return;
    const fields = new FormData(event.currentTarget);
    const body: components["schemas"]["PasswordLogin"] = {
      username: String(fields.get("username")).trim(),
      password: String(fields.get("password")),
    };
    setPending(true);
    setFailure("");
    try {
      await apiPost("/auth/password", body);
      onEnter();
    } catch (err) {
      setFailure(err instanceof ApiError && err.status !== 422 ? err.message : "登录失败，请检查用户名和密码后重试。");
    } finally {
      setPending(false);
    }
  }

  return (
    <main className="login-page">
      <section className="login-card" aria-labelledby="signin-heading">
        <header className="login-header">
          <img className="login-logo" src="/brand/autoeval-logo.svg" alt="AutoEval" />
          <h1 id="signin-heading">登录工作空间</h1>
          {!localMode && <p className="login-sub">使用管理员分配的用户名和密码登录。</p>}
        </header>
        {message && <div className="login-error" role="alert"><AlertCircle size={16} />{message}</div>}
        {!message && notice && <div className="login-notice" role="status">{notice}</div>}
        {localMode ? (
          <div className="login-local">
            <p>当前为本地开发模式，无需登录。</p>
            <button className="primary" type="button" onClick={onEnter}><LogIn size={16} />进入控制台</button>
          </div>
        ) : (
          <>
            <form className="login-form" onSubmit={submit}>
              <label htmlFor="signin-username">用户名</label>
              <input id="signin-username" name="username" autoComplete="username" autoCapitalize="none"
                spellCheck={false} placeholder="输入用户名" maxLength={64} required />
              <label htmlFor="signin-password">密码</label>
              <div className="login-password">
                <input id="signin-password" name="password" type={showPassword ? "text" : "password"}
                  autoComplete="current-password" placeholder="输入密码" maxLength={128} required />
                <button type="button" onClick={() => setShowPassword(!showPassword)}
                  aria-label={showPassword ? "隐藏密码" : "显示密码"}>
                  {showPassword ? <EyeOff size={17} /> : <Eye size={17} />}
                </button>
              </div>
              <button className="primary login-submit" type="submit" disabled={pending}>
                {pending ? "正在登录…" : "登录"}<ArrowRight size={16} />
              </button>
            </form>
            <div className="login-divider">其他登录方式</div>
            <div className="login-actions">
              {oauthOptions.map(({ key, name, Icon }) => {
                if (providers.status === "ready" && providers.list.some(p => p.provider === key)) {
                  return <a key={key} className="login-button" aria-label={`使用 ${name} 登录`}
                    href={`/api/autoeval/v1/auth/login/${key}`}><Icon />{name}</a>;
                }
                const status = providers.status === "ready" ? "未配置" : providers.status === "loading" ? "读取中" : "不可用";
                return <button key={key} className="login-button" type="button" disabled>
                  <Icon /><span>{name}</span><small>{status}</small>
                </button>;
              })}
            </div>
            {providers.status === "failed" && <div className="login-provider-error" role="status">
              第三方登录方式读取失败。<button className="login-retry" onClick={onRetry}>重试</button>
            </div>}
          </>
        )}
      </section>
    </main>
  );
}

function GitHubIcon() {
  return (
    <svg width="20" height="20" viewBox="0 0 16 16" aria-hidden="true">
      <path
        fill="currentColor"
        d="M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66.07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82.64-.18 1.32-.27 2-.27.68 0 1.36.09 2 .27 1.53-1.03 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12.51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.01 8.01 0 0 0 16 8c0-4.42-3.58-8-8-8Z"
      />
    </svg>
  );
}

function GitCodeIcon() {
  return (
    <svg
      width="20"
      height="20"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="2"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <circle cx="6" cy="6" r="2.5" />
      <circle cx="18" cy="6" r="2.5" />
      <circle cx="12" cy="18" r="2.5" />
      <path d="M6 8.5v4.5M18 8.5v4.5M8.5 6h7M6 13.5c3.5 0 3.5 3 6 3" />
    </svg>
  );
}