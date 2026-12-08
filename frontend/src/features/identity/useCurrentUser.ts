import { useEffect, useState } from "react";
import { apiGet, ApiError } from "../../shared/api";
import type { components } from "../../shared/types/api";

export type CurrentUser = components["schemas"]["CurrentUserView"];
export type ProviderOption = components["schemas"]["ProviderOption"];

export type AuthState =
  | { status: "loading" }
  | { status: "guest" }
  | { status: "error" }
  | { status: "signed-in"; user: CurrentUser };

export type ProvidersState =
  | { status: "loading" }
  | { status: "failed" }
  | { status: "ready"; list: ProviderOption[] };

// 读取当前会话用户。只有 401 才算明确的“未登录”（访客）；
// 网络失败或 5xx 视为身份无法确认（error），由登录守卫拦截并提示，
// 绝不当作访客放行——访客只有在后端确认（local 模式返回本地操作员、
// OAuth 模式校验会话成功）之后才能进入应用。
// SESSION_INVALID（曾登录但会话已失效/被吊销）与 NOT_AUTHENTICATED
// （从未登录）分开处理：仅在会话失效时才提示“重新登录”。
export function useCurrentUser(): {
  auth: AuthState;
  refresh: () => void;
  reLoginNotice: string | null;
} {
  const [auth, setAuth] = useState<AuthState>({ status: "loading" });
  const [reLoginNotice, setReLoginNotice] = useState<string | null>(null);
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    let active = true;
    const controller = new AbortController();
    setAuth({ status: "loading" });
    setReLoginNotice(null);
    apiGet<CurrentUser>("/auth/me", controller.signal)
      .then((user) => {
        if (active) setAuth({ status: "signed-in", user });
      })
      .catch((error: unknown) => {
        if (!active) return;
        if (error instanceof ApiError && error.status === 401) {
          setAuth({ status: "guest" });
          if (error.code === "SESSION_INVALID") {
            setReLoginNotice(error.message);
          }
        } else {
          setAuth({ status: "error" });
        }
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [attempt]);
  return { auth, refresh: () => setAttempt((value) => value + 1), reLoginNotice };
}

// 读取可用登录方式。请求失败（failed）与空列表（ready + []）是两种不同状态：
// 第三方入口根据两种状态分别显示重试或未配置，用户名表单独立可用。
export function useGateProviders(guest: boolean): { providers: ProvidersState; reload: () => void } {
  const [providers, setProviders] = useState<ProvidersState>({ status: "loading" });
  const [attempt, setAttempt] = useState(0);
  useEffect(() => {
    if (!guest) return;
    let active = true;
    const controller = new AbortController();
    setProviders({ status: "loading" });
    apiGet<ProviderOption[]>("/auth/providers", controller.signal)
      .then((list) => {
        if (active) setProviders({ status: "ready", list });
      })
      .catch(() => {
        if (active) setProviders({ status: "failed" });
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [guest, attempt]);
  return { providers, reload: () => setAttempt((value) => value + 1) };
}