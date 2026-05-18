"use client";
import { useCallback, useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { AdminRoute } from "@/components/AuthGate";
import { api, type PendingUser } from "@/lib/api";

export default function AdminPage() {
  return (
    <AdminRoute>
      <AdminInner />
    </AdminRoute>
  );
}

function AdminInner() {
  const [pending, setPending] = useState<PendingUser[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const rows = await api.adminPending();
      setPending(rows);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  async function decide(userId: number, kind: "approve" | "reject") {
    setBusyId(userId);
    try {
      if (kind === "approve") await api.adminApprove(userId);
      else await api.adminReject(userId);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="space-y-6 max-w-4xl">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          Admin &middot; pending access requests
        </h1>
        <p className="mt-1 text-muted-foreground">
          Approve to grant the user access to the platform, or reject if
          the request is not authorised.
        </p>
      </div>

      <Card>
        <CardHeader>
          <CardTitle className="text-base">Pending users</CardTitle>
          <CardDescription>
            {pending.length === 0
              ? "No pending requests right now."
              : `${pending.length} request${pending.length === 1 ? "" : "s"} awaiting review.`}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {error && (
            <div className="mb-4 rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-sm">
              {error}
            </div>
          )}

          {loading && (
            <div className="py-6 text-center text-sm text-muted-foreground">
              Loading&hellip;
            </div>
          )}

          {!loading && pending.length > 0 && (
            <table className="w-full text-sm">
              <thead className="text-left">
                <tr className="text-xs uppercase tracking-wide text-muted-foreground border-b">
                  <th className="py-2 pr-4">Email</th>
                  <th className="py-2 pr-4">Requested</th>
                  <th className="py-2 text-right">Action</th>
                </tr>
              </thead>
              <tbody>
                {pending.map((u) => (
                  <tr key={u.id} className="border-b last:border-b-0">
                    <td className="py-3 pr-4 font-medium text-ey-black">{u.email}</td>
                    <td className="py-3 pr-4 text-muted-foreground">
                      {new Date(u.created_at).toLocaleString()}
                    </td>
                    <td className="py-3 text-right space-x-2">
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={busyId === u.id}
                        onClick={() => decide(u.id, "reject")}
                      >
                        Reject
                      </Button>
                      <Button
                        size="sm"
                        disabled={busyId === u.id}
                        onClick={() => decide(u.id, "approve")}
                      >
                        {busyId === u.id ? "…" : "Approve"}
                      </Button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
