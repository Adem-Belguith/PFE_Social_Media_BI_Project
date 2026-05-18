"use client";
import { useEffect, useState, type FormEvent } from "react";
import Link from "next/link";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api, type AuthConfig } from "@/lib/api";

export default function SignupPage() {
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [captchaToken, setCaptchaToken] = useState<string | null>(null);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  // Pull auth config so we know whether to render the CAPTCHA widget.
  useEffect(() => {
    api.authConfig().then(setConfig).catch(() => setConfig({ captcha_enabled: false, captcha_provider: null, captcha_site_key: "" }));
  }, []);

  // hCaptcha widget — loaded lazily and only when enabled. Done inline
  // here (without the @hcaptcha/react-hcaptcha package) to keep deps
  // small. We script-inject the hCaptcha JS once and define the global
  // callback that the widget invokes on success.
  useEffect(() => {
    if (!config?.captcha_enabled || !config.captcha_site_key) return;
    if (document.getElementById("hcaptcha-script")) return;
    const script = document.createElement("script");
    script.id = "hcaptcha-script";
    script.src = "https://js.hcaptcha.com/1/api.js";
    script.async = true;
    script.defer = true;
    document.head.appendChild(script);

    // hCaptcha's data-callback expects a global named function.
    (window as unknown as { onHCaptchaSuccess?: (t: string) => void }).onHCaptchaSuccess = (
      token: string
    ) => setCaptchaToken(token);
  }, [config]);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    if (password !== confirm) {
      setError("Passwords don't match.");
      return;
    }
    if (config?.captcha_enabled && !captchaToken) {
      setError("Please complete the CAPTCHA challenge.");
      return;
    }
    setSubmitting(true);
    try {
      await api.signup(email, password, captchaToken ?? undefined);
      setDone(true);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setError(msg.replace(/^\d+\s\w+:\s*/, ""));
    } finally {
      setSubmitting(false);
    }
  }

  if (done) {
    return (
      <div className="max-w-md mx-auto mt-10">
        <Card className="border-l-4 border-l-ey-yellow">
          <CardHeader>
            <CardTitle className="text-2xl">Request submitted</CardTitle>
            <CardDescription>
              We&rsquo;ll email you once an administrator reviews your
              account.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <p className="text-sm text-muted-foreground">
              You won&rsquo;t be able to sign in until your request is
              approved. Approval is usually fast &mdash; check back later
              or contact your Express FM administrator.
            </p>
            <Link href="/login" className="inline-block mt-4">
              <Button variant="outline">Back to sign in</Button>
            </Link>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="max-w-md mx-auto mt-10">
      <Card>
        <CardHeader>
          <CardTitle className="text-2xl">Request access</CardTitle>
          <CardDescription>
            Create an account. An administrator will review your request
            before you can sign in.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={onSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="email">Work email</Label>
              <Input
                id="email"
                type="email"
                required
                autoComplete="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@expressfm.tn"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="password">Password</Label>
              <Input
                id="password"
                type="password"
                required
                minLength={8}
                autoComplete="new-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
              <p className="text-xs text-muted-foreground">
                At least 8 characters, with a letter and a digit.
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="confirm">Confirm password</Label>
              <Input
                id="confirm"
                type="password"
                required
                autoComplete="new-password"
                value={confirm}
                onChange={(e) => setConfirm(e.target.value)}
              />
            </div>

            {config?.captcha_enabled && config.captcha_site_key && (
              <div
                className="h-captcha mt-2"
                data-sitekey={config.captcha_site_key}
                data-callback="onHCaptchaSuccess"
              />
            )}

            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-sm">
                {error}
              </div>
            )}

            <Button type="submit" disabled={submitting} size="lg" className="w-full">
              {submitting ? "Submitting…" : "Request access"}
            </Button>
          </form>

          <p className="mt-6 text-center text-sm text-muted-foreground">
            Already have an account?{" "}
            <Link
              href="/login"
              className="text-ey-black underline underline-offset-2 decoration-ey-yellow decoration-2 hover:decoration-ey-black"
            >
              Sign in
            </Link>
          </p>
        </CardContent>
      </Card>
    </div>
  );
}
