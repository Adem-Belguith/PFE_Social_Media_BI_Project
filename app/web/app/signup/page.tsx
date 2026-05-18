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

export default function SignupPage() {
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [captchaToken, setCaptchaToken] = useState<string | null>(null);
  const [config, setConfig] = useState<AuthConfig | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [verifying, setVerifying] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  // Pull auth config so we know whether to render the CAPTCHA widget.
  useEffect(() => {
    api.authConfig().then(setConfig).catch(() => setConfig({ captcha_enabled: false, captcha_provider: null, captcha_site_key: "", email_verification_enabled: false }));
  }, []);

  // reCAPTCHA v3 script — load it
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

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    if (password !== confirm) {
      setError("Passwords don't match.");
      return;
    }
    setSubmitting(true);
    setVerifying(true);
    
    // Get reCAPTCHA token if enabled
    let token: string | undefined;
    const siteKey = process.env.NEXT_PUBLIC_RECAPTCHA_SITE_KEY;
    if (siteKey && (window as any).grecaptcha) {
      try {
        token = await (window as any).grecaptcha.execute(siteKey, { action: "signup" });
      } catch (err) {
        setVerifying(false);
        setError("reCAPTCHA error. Please try again.");
        setSubmitting(false);
        return;
      }
    }
    
    setVerifying(false);
    
    try {
      const r = await api.signup(email, password, token);
      // If the API issued a verification code, send the user to the
      // /verify-email page with the email prefilled. Otherwise (no SMTP
      // configured) the signup already pre-verified — show the
      // "request submitted, await admin" card.
      if (r.verification_required) {
        router.replace(`/verify-email?email=${encodeURIComponent(email)}`);
      } else {
        setDone(true);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setError(msg.replace(/^\d+\s\w+:\s*/, ""));
    } finally {
      setSubmitting(false);
    }
  }

  if (done) {
    return (
      <div className="max-w-md mx-auto mt-10 px-4">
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
              or contact your Newsroom administrator.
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
    <div className="max-w-md mx-auto mt-10 px-4">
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
                placeholder="you@example.com"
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
