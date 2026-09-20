import React, { useState } from 'react';
import { useLocation, useNavigate } from 'react-router-dom';
import { chatAuthApi } from '../lib/api';
import { getChatIdentity, saveChatAuth } from '../lib/chatAuth';
import { Button } from '../components/ui/Button';
import { Field, Input } from '../components/ui/Field';

/** 聊天端登录：租户编码 + 用户名密码，成功后回到 redirect 或 /chat */
export const ChatLoginPage: React.FC = () => {
  const stored = getChatIdentity();
  const [tenantCode, setTenantCode] = useState(stored?.tenantId || 'default');
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [submitting, setSubmitting] = useState(false);

  const navigate = useNavigate();
  const location = useLocation();

  const submitLogin = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!tenantCode.trim() || !username.trim() || !password) {
      setError('租户编码、账号和密码都不能为空。');
      return;
    }
    setError('');
    setSubmitting(true);
    try {
      const result = await chatAuthApi.login({
        tenantCode: tenantCode.trim(),
        username: username.trim(),
        password,
      });
      saveChatAuth(result);
      const redirect = new URLSearchParams(location.search).get('redirect');
      navigate(redirect && redirect.startsWith('/chat') ? redirect : '/chat', { replace: true });
    } catch (loginError) {
      setError(loginError instanceof Error ? loginError.message : '登录失败，请稍后重试。');
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <section className="grid min-h-dvh place-items-center bg-background p-6">
      <div className="grid w-full max-w-[900px] grid-cols-1 overflow-hidden rounded-xl border border-border bg-card shadow-sm md:grid-cols-[1.1fr_0.9fr]">
        <div className="flex flex-col justify-center gap-3 border-b border-border bg-secondary/40 p-8 md:border-b-0 md:border-r">
          <h1 className="text-lg font-semibold text-foreground">企业知识问答</h1>
          <p className="text-xs leading-relaxed text-muted-foreground">
            账号按租户隔离，登录后只能检索和查看本租户的文档与会话。
          </p>
        </div>

        <form className="flex flex-col justify-center gap-4 p-8" onSubmit={submitLogin}>
          <div>
            <p className="text-2xs font-medium uppercase tracking-wider text-primary">聊天入口</p>
            <h2 className="mt-1 text-sm font-medium text-foreground">登录</h2>
          </div>

          <Field label="租户编码" required>
            <Input
              value={tenantCode}
              onChange={(event) => setTenantCode(event.target.value)}
              placeholder="例如 default"
              autoComplete="organization"
            />
          </Field>

          <Field label="账号" required>
            <Input
              value={username}
              onChange={(event) => setUsername(event.target.value)}
              placeholder="请输入账号"
              autoComplete="username"
            />
          </Field>

          <Field label="密码" required>
            <Input
              type="password"
              value={password}
              onChange={(event) => setPassword(event.target.value)}
              placeholder="请输入密码"
              autoComplete="current-password"
            />
          </Field>

          {error ? (
            <p className="text-xs text-destructive" role="alert">
              {error}
            </p>
          ) : null}

          <Button type="submit" disabled={submitting} className="w-full">
            {submitting ? '登录中…' : '登录'}
          </Button>
        </form>
      </div>
    </section>
  );
};
