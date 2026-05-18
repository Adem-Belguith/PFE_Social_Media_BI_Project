"use client";
import { useState, type FormEvent } from "react";
import Image from "next/image";
import Link from "next/link";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { api } from "@/lib/api";

export default function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);

  async function onSubmit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setLoading(true);

    console.log("[forgot-password] Form submitted with email:", email);

    try {
      console.log("[forgot-password] Calling api.forgotPassword...");
      const response = await api.forgotPassword(email);
      console.log("[forgot-password] API response:", response);
      
      if (response.ok) {
        console.log("[forgot-password] Success! Setting submitted=true");
        setSubmitted(true);
      } else {
        const errMsg = response.message || "Failed to send reset link. Please try again.";
        console.error("[forgot-password] API returned error:", errMsg);
        setError(errMsg);
      }
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      console.error("[forgot-password] Exception:", err);
      setError(msg.replace(/^\d+\s\w+:\s*/, ""));
    } finally {
      setLoading(false);
    }
  }

  if (submitted) {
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
            <CardTitle className="text-2xl">Check your email</CardTitle>
            <CardDescription>
              If an account exists for {email}, you&rsquo;ll receive a password reset link shortly.
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <p className="text-sm text-muted-foreground">
              Check your inbox and follow the link to reset your password. The link is valid for 1 hour.
            </p>
            <p className="text-xs text-muted-foreground">
              Didn&rsquo;t receive the email? Check your spam folder or{" "}
              <button
                onClick={() => setSubmitted(false)}
                className="text-ey-yellow hover:underline font-medium"
              >
                try again
              </button>
              .
            </p>
            <Link href="/login">
              <Button variant="outline" className="w-full">
                Back to sign in
              </Button>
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
          <CardTitle className="text-2xl">Reset password</CardTitle>
          <CardDescription>
            Enter your email address and we&rsquo;ll send you a link to reset your password.
          </CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={onSubmit} className="space-y-4">
            {error && (
              <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-sm">
                {error}
              </div>
            )}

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
                disabled={loading}
              />
            </div>

            <Button type="submit" size="lg" className="w-full" disabled={loading}>
              {loading ? "Sending..." : "Send reset link"}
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
