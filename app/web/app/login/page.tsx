"use client";
import { useEffect, useState, type FormEvent } from "react";
import Image from "next/image";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api, type AuthConfig } from "@/lib/api";
import { useAuth } from "@/lib/auth-context";

export default function LoginPage() {
  const router = useRouter();
  const { status, refresh } = useAuth();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [captchaToken, setCaptchaToken] = useState<string | null>(null);

  // Auth config (whether to render CAPTCHA). One round-trip on mount.
  useEffect(() => {
    api.authConfig()
      .then(setConfig)
      .catch(() => setConfig({ captcha_enabled: false, captcha_provider: null, captcha_site_key: "", email_verification_enabled: false }));
  }, []);

  // Lazy hCaptcha script — only injected when the site key is configured.
  // Defines window.onHCaptchaLogin as the data-callback the widget invokes.
  useEffect(() => {
    if (!config?.captcha_enabled || !config.captcha_site_key) return;
    if (document.getElementById("hcaptcha-script")) {
      (window as unknown as { onHCaptchaLogin?: (t: string) => void }).onHCaptchaLogin = (t) => setCaptchaToken(t);
      return;
    }
    const script = document.createElement("script");
    script.id = "hcaptcha-script";
    script.src = "https://js.hcaptcha.com/1/api.js";
    script.async = true;
    script.defer = true;
    document.head.appendChild(script);
    (window as unknown as { onHCaptchaLogin?: (t: string) => void }).onHCaptchaLogin = (t) => setCaptchaToken(t);
  }, [config]);

  // If already signed in, kick to home.
  useEffect(() => {
    if (status === "authenticated") router.replace("/");
  }, [status, router]);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    if (config?.captcha_enabled && !captchaToken) {
      setError("Please complete the CAPTCHA challenge.");
      return;
    }
    setSubmitting(true);
    setError(null);
    try {
      await api.login(email, password, captchaToken ?? undefined);
      await refresh();
      router.replace("/");
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      // Strip the "401 Unauthorized: " prefix so the user just sees
      // "Invalid email or password." instead of an HTTP code.
      setError(msg.replace(/^\d+\s\w+:\s*/, ""));
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <div className="max-w-md mx-auto mt-10 px-4">
      {/* brand mark above the card — auth pages don't render the
          dark top nav so the user has no other context for which app
          they're signing into. */}
      <Link href="/" className="flex flex-col items-center gap-3 mb-6">
        <div className="w-20 h-20 rounded-md bg-ey-yellow flex items-center justify-center p-2 shadow-md">
          <Image
            src="/logo.png"
            alt="Engagement Intelligence"
            width={64}
            height={64}
            className="object-contain"
            priority
            unoptimized
          />
        </div>
        <span className="text-sm font-medium text-ey-grey-700 tracking-wide">
          Newsroom
        </span>
      </Link>
      <Card>
        <CardHeader>
          <CardTitle className="text-2xl">Sign in</CardTitle>
          <CardDescription>
            Access Newsroom&rsquo;s editorial intelligence platform.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={onSubmit} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="email">Email</Label>
              <Input
                id="email"
                type="email"
                required
                autoComplete="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@example.com"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="password">Password</Label>
              <Input
                id="password"
                type="password"
                required
                autoComplete="current-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
              />
            </div>

            {config?.captcha_enabled && config.captcha_site_key && (
              <div
                className="h-captcha"
                data-sitekey={config.captcha_site_key}
                data-callback="onHCaptchaLogin"
              />
            )}

            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-sm">
                {error}
              </div>
            )}

            <Button type="submit" disabled={submitting} size="lg" className="w-full">
              {submitting ? "Signing in…" : "Sign in"}
            </Button>
          </form>

          <p className="mt-6 text-center text-sm text-muted-foreground">
            Don&rsquo;t have an account?{" "}
            <Link
              href="/signup"
              className="text-ey-black underline underline-offset-2 decoration-ey-yellow decoration-2 hover:decoration-ey-black"
            >
              Request access
            </Link>
          </p>
        </CardContent>
      </Card>
    </div>
  );
}
