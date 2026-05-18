"use client";
import { Suspense, useEffect, useState, type FormEvent } from "react";
import Image from "next/image";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api } from "@/lib/api";

// /verify-email — entry point after signup when SMTP is configured.
// Reads ?email=<addr> from the URL (set by the signup redirect) so the
// user doesn't have to retype it.

export default function VerifyEmailPage() {
  return (
    <Suspense fallback={<div className="py-24 text-center text-muted-foreground">Loading…</div>}>
      <VerifyInner />
    </Suspense>
  );
}

function VerifyInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const presetEmail = searchParams?.get("email") ?? "";

  const [email, setEmail] = useState(presetEmail);
  const [code, setCode] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [resending, setResending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  useEffect(() => {
    if (presetEmail) setEmail(presetEmail);
  }, [presetEmail]);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setSubmitting(true);
    setError(null);
    setInfo(null);
    try {
      await api.verifyEmail(email, code);
      setDone(true);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setError(msg.replace(/^\d+\s\w+:\s*/, ""));
    } finally {
      setSubmitting(false);
    }
  }

  async function onResend() {
    setResending(true);
    setError(null);
    try {
      const r = await api.resendVerification(email);
      setInfo(r.message);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setResending(false);
    }
  }

  const logoHeader = (
    <Link href="/" className="flex flex-col items-center gap-3 mb-6">
      <div className="w-20 h-20 rounded-md bg-ey-yellow flex items-center justify-center p-2 shadow-md">
        <Image src="/logo.png" alt="Engagement Intelligence" width={64} height={64} className="object-contain" priority unoptimized />
      </div>
      <span className="text-sm font-medium text-ey-grey-700 tracking-wide">Newsroom</span>
    </Link>
  );

  if (done) {
    return (
      <div className="max-w-md mx-auto mt-10 px-4">
        {logoHeader}
        <Card className="border-l-4 border-l-ey-yellow">
          <CardHeader>
            <CardTitle className="text-2xl">Email verified</CardTitle>
            <CardDescription>Your account is now awaiting administrator approval.</CardDescription>
          </CardHeader>
          <CardContent>
            <p className="text-sm text-muted-foreground">
              An administrator has been notified and will review your request
              shortly. You&rsquo;ll be able to sign in as soon as it&rsquo;s
              approved.
            </p>
            <Button onClick={() => router.replace("/login")} variant="outline" className="mt-4">
              Back to sign in
            </Button>
          </CardContent>
        </Card>
      </div>
    );
  }

  return (
    <div className="max-w-md mx-auto mt-10 px-4">
      {logoHeader}
      <Card>
        <CardHeader>
          <CardTitle className="text-2xl">Verify your email</CardTitle>
          <CardDescription>
            We sent a 6-digit code to your inbox. Enter it below to activate
            your account.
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
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="you@example.com"
              />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="code">Verification code</Label>
              <Input
                id="code"
                type="text"
                inputMode="numeric"
                pattern="[0-9]{6}"
                maxLength={6}
                required
                value={code}
                onChange={(e) => setCode(e.target.value.replace(/\D/g, ""))}
                placeholder="123456"
                className="text-center text-xl tracking-[0.5em] font-mono"
              />
              <p className="text-xs text-muted-foreground">
                Codes expire after 30 minutes.
              </p>
            </div>

            {info && (
              <div className="rounded-md border border-emerald-500/40 bg-emerald-50 text-emerald-800 px-3 py-2 text-sm">
                {info}
              </div>
            )}
            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-sm">
                {error}
              </div>
            )}

            <Button type="submit" disabled={submitting || code.length !== 6} size="lg" className="w-full">
              {submitting ? "Verifying…" : "Verify email"}
            </Button>

            <div className="text-center pt-2">
              <button
                type="button"
                onClick={onResend}
                disabled={resending || !email}
                className="text-sm text-ey-grey-700 hover:text-ey-black underline underline-offset-2 decoration-ey-yellow decoration-2 disabled:opacity-50"
              >
                {resending ? "Sending…" : "Didn't get the code? Resend it."}
              </button>
            </div>
          </form>
        </CardContent>
      </Card>
    </div>
  );
}
