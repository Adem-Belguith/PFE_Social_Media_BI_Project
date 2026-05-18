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

// Next.js 14 requires useSearchParams() consumers to sit inside a
// <Suspense> boundary so the build can statically prerender the shell
// and hydrate the dynamic part client-side.
export default function ResetPasswordPage() {
  return (
    <Suspense
      fallback={
        <div className="py-24 text-center text-sm text-muted-foreground">
          Loading&hellip;
        </div>
      }
    >
      <ResetPasswordInner />
    </Suspense>
  );
}

type Strength = "weak" | "fair" | "strong";

function ResetPasswordInner() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const token = searchParams.get("token");

  const [password, setPassword] = useState("");
  const [confirmPassword, setConfirmPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [success, setSuccess] = useState(false);
  const [loading, setLoading] = useState(false);
  const [strength, setStrength] = useState<Strength>("weak");

  useEffect(() => {
    if (!password) {
      setStrength("weak");
      return;
    }
    let score = 0;
    if (password.length >= 8) score++;
    if (password.length >= 12) score++;
    if (/[a-z]/.test(password) && /[A-Z]/.test(password)) score++;
    if (/[0-9]/.test(password)) score++;
    if (/[!@#$%^&*]/.test(password)) score++;
    if (score <= 2) setStrength("weak");
    else if (score <= 3) setStrength("fair");
    else setStrength("strong");
  }, [password]);

  useEffect(() => {
    if (!token) {
      setError("Invalid or missing reset token. Please request a new password reset.");
    }
  }, [token]);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);

    if (!token) {
      setError("Reset token is missing. Please request a new password reset.");
      return;
    }
    if (password.length < 8) {
      setError("Password must be at least 8 characters long.");
      return;
    }
    if (password !== confirmPassword) {
      setError("Passwords do not match.");
      return;
    }

    setLoading(true);
    try {
      const response = await api.resetPassword(token, password);
      if (response.ok) {
        setSuccess(true);
        setTimeout(() => router.push("/login"), 3000);
      } else {
        setError(response.message || "Failed to reset password.");
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setError(msg.replace(/^\d+\s\w+:\s*/, ""));
    } finally {
      setLoading(false);
    }
  }

  if (success) {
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
            <CardTitle className="text-2xl">Password reset</CardTitle>
            <CardDescription>
              Your password has been changed. You can now sign in with your
              new credentials.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <p className="text-xs text-muted-foreground">
              Redirecting to sign in in a few seconds&hellip;
            </p>
            <Link href="/login">
              <Button size="lg" className="w-full">
                Go to sign in
              </Button>
            </Link>
          </CardContent>
        </Card>
      </div>
    );
  }

  const mismatch = confirmPassword.length > 0 && password !== confirmPassword;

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
          <CardTitle className="text-2xl">Reset password</CardTitle>
          <CardDescription>Choose a new password for your account.</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={onSubmit} className="space-y-4">
            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-sm">
                {error}
              </div>
            )}

            <div className="space-y-1.5">
              <Label htmlFor="password">New password</Label>
              <Input
                id="password"
                type="password"
                required
                autoComplete="new-password"
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="At least 8 characters"
                disabled={loading}
              />

              {password && (
                <div className="mt-2 space-y-1.5">
                  <div className="flex items-center justify-between">
                    <span className="text-xs text-muted-foreground">Strength</span>
                    <span
                      className={
                        strength === "weak"
                          ? "text-xs font-medium text-destructive"
                          : strength === "fair"
                          ? "text-xs font-medium text-ey-black"
                          : "text-xs font-medium text-emerald-700"
                      }
                    >
                      {strength.charAt(0).toUpperCase() + strength.slice(1)}
                    </span>
                  </div>
                  <div className="w-full bg-muted h-1.5 rounded-full overflow-hidden">
                    <div
                      className={
                        strength === "weak"
                          ? "h-full w-1/3 bg-destructive transition-all"
                          : strength === "fair"
                          ? "h-full w-2/3 bg-ey-yellow transition-all"
                          : "h-full w-full bg-emerald-500 transition-all"
                      }
                    />
                  </div>
                  <ul className="text-xs text-muted-foreground space-y-0.5 pt-1">
                    <Rule ok={password.length >= 8}>At least 8 characters</Rule>
                    <Rule ok={/[a-z]/.test(password) && /[A-Z]/.test(password)}>
                      Mix of uppercase and lowercase
                    </Rule>
                    <Rule ok={/[0-9]/.test(password)}>At least one number</Rule>
                    <Rule ok={/[!@#$%^&*]/.test(password)}>
                      At least one special character (!@#$%^&amp;*)
                    </Rule>
                  </ul>
                </div>
              )}
            </div>

            <div className="space-y-1.5">
              <Label htmlFor="confirmPassword">Confirm password</Label>
              <Input
                id="confirmPassword"
                type="password"
                required
                autoComplete="new-password"
                value={confirmPassword}
                onChange={(e) => setConfirmPassword(e.target.value)}
                placeholder="Re-enter your new password"
                disabled={loading}
              />
              {mismatch && (
                <p className="text-xs text-destructive">Passwords do not match.</p>
              )}
            </div>

            <Button
              type="submit"
              size="lg"
              className="w-full"
              disabled={loading || !password || !confirmPassword || mismatch}
            >
              {loading ? "Resetting password…" : "Reset password"}
            </Button>
          </form>

          <p className="mt-6 text-center text-sm text-muted-foreground">
            Remember your password?{" "}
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

function Rule({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return (
    <li className={ok ? "text-emerald-700" : ""}>
      {ok ? "✓" : "○"} {children}
    </li>
  );
}
