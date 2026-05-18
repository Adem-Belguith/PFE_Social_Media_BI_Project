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
  const [verifying, setVerifying] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [captchaToken, setCaptchaToken] = useState<string | null>(null);

  // Auth config (whether to render CAPTCHA). One round-trip on mount.
  useEffect(() => {
    api.authConfig()
      .then(setConfig)
      .catch(() => setConfig({ captcha_enabled: false, captcha_provider: null, captcha_site_key: "", email_verification_enabled: false }));
  }, []);

  // Lazy reCAPTCHA v3 script
  useEffect(() => {
    const siteKey = process.env.NEXT_PUBLIC_RECAPTCHA_SITE_KEY;
    if (!siteKey) return;
    if (document.getElementById("recaptcha-script")) return;
    const script = document.createElement("script");
    script.id = "recaptcha-script";
    script.src = `https://www.google.com/recaptcha/api.js?render=${siteKey}`;
    script.async = true;
    script.defer = true;
    document.head.appendChild(script);
  }, []);

  // If already signed in, kick to home.
  useEffect(() => {
    if (status === "authenticated") router.replace("/");
  }, [status, router]);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setSubmitting(true);
    setVerifying(true);
    setError(null);
    
    // Get reCAPTCHA token if enabled
    let token: string | undefined;
    const siteKey = process.env.NEXT_PUBLIC_RECAPTCHA_SITE_KEY;
    if (siteKey && (window as any).grecaptcha) {
      try {
        token = await (window as any).grecaptcha.execute(siteKey, { action: "login" });
      } catch (err) {
        setVerifying(false);
        setError("reCAPTCHA error. Please try again.");
        setSubmitting(false);
        return;
      }
    }
    
    setVerifying(false);
    
    try {
      await api.login(email, password, token);
      await refresh();
      router.replace("/");
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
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
        <Image
          src="/logo-black.png"
          alt="Engagement Intelligence"
          width={80}
          height={80}
          className="object-contain"
          priority
          unoptimized
        />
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

            {verifying && (
              <div className="rounded-md border border-blue-200 bg-blue-50 text-blue-700 px-3 py-2 text-sm flex items-center gap-2">
                <span className="inline-block w-3 h-3 bg-blue-600 rounded-full animate-pulse" />
                Verifying…
              </div>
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

          <div className="mt-4 text-center text-xs text-muted-foreground">
            <Link href="/forgot-password" className="text-ey-yellow hover:underline font-medium">
              Forgot password?
            </Link>
          </div>

          <p className="mt-6 text-center text-sm text-muted-foreground">
            Don&rsquo;t have an account?{" "}
            <Link
              href="/signup"
              className="text-ey-black underline underline-offset-2 decoration-ey-yellow decoration-2 hover:decoration-ey-black"
            >
              Request access
            </Link>
          </p>

          {process.env.NEXT_PUBLIC_RECAPTCHA_SITE_KEY && (
            <p className="mt-6 text-center text-xs text-muted-foreground">
              This site is protected by reCAPTCHA and the Google{" "}
              <a href="https://policies.google.com/privacy" className="hover:underline">Privacy Policy</a> and{" "}
              <a href="https://policies.google.com/terms" className="hover:underline">Terms of Service</a> apply.
            </p>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
