"use client";
import { useCallback, useEffect, useState } from "react";
import { Card, CardContent, CardHeader, CardTitle, CardDescription } from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { AdminRoute } from "@/components/AuthGate";
import { api, type AdminUser, type PendingUser } from "@/lib/api";
import { cn } from "@/lib/utils";
import { useAuth } from "@/lib/auth-context";

// /admin — two-tab dashboard:
//   - Pending: just the users awaiting approval (the quick action surface)
//   - All users: full directory with block/unblock/delete + status pills
//
// AdminRoute wraps the inner content; non-admin authenticated users are
// redirected to / before they see anything.

type Tab = "pending" | "all";

export default function AdminPage() {
  return (
    <AdminRoute>
      <AdminInner />
    </AdminRoute>
  );
}

function AdminInner() {
  const { user: me } = useAuth();
  const [tab, setTab] = useState<Tab>("pending");
  const [pending, setPending] = useState<PendingUser[]>([]);
  const [allUsers, setAllUsers] = useState<AdminUser[]>([]);
  const [loading, setLoading] = useState(true);
  const [busyId, setBusyId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [p, all] = await Promise.all([api.adminPending(), api.adminUsers()]);
      setPending(p);
      setAllUsers(all);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    load();
  }, [load]);

  async function decidePending(userId: number, kind: "approve" | "reject") {
    setBusyId(userId);
    setError(null);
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

  async function userAction(userId: number, kind: "approve" | "block" | "unblock" | "delete") {
    if (kind === "delete") {
      const ok = window.confirm("Permanently delete this account? This can't be undone.");
      if (!ok) return;
    }
    setBusyId(userId);
    setError(null);
    try {
      if (kind === "approve") await api.adminApprove(userId);
      else if (kind === "block") await api.adminBlock(userId);
      else if (kind === "unblock") await api.adminUnblock(userId);
      else if (kind === "delete") await api.adminDeleteUser(userId);
      await load();
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="space-y-6 max-w-5xl">
      <div>
        <h1 className="text-3xl font-semibold tracking-tight text-ey-black">
          Administration
        </h1>
        <p className="mt-1 text-muted-foreground">
          Review access requests, manage existing accounts, and control who
          can use the Express FM platform.
        </p>
      </div>

      {/* Tabs */}
      <div className="flex gap-1 border-b">
        <TabButton active={tab === "pending"} onClick={() => setTab("pending")}>
          Pending requests {pending.length > 0 && <CountBadge n={pending.length} />}
        </TabButton>
        <TabButton active={tab === "all"} onClick={() => setTab("all")}>
          All users <span className="ml-1 text-xs text-muted-foreground">({allUsers.length})</span>
        </TabButton>
      </div>

      {error && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 text-destructive px-3 py-2 text-sm">
          {error}
        </div>
      )}

      {loading ? (
        <div className="py-12 text-center text-sm text-muted-foreground">Loading…</div>
      ) : tab === "pending" ? (
        <PendingTab pending={pending} busyId={busyId} onDecide={decidePending} />
      ) : (
        <AllUsersTab users={allUsers} meId={me?.id ?? -1} busyId={busyId} onAction={userAction} />
      )}
    </div>
  );
}

function TabButton({ active, onClick, children }: { active: boolean; onClick: () => void; children: React.ReactNode }) {
  return (
    <button
      onClick={onClick}
      className={cn(
        "px-4 py-2 -mb-px text-sm font-medium border-b-2 transition-colors",
        active
          ? "border-ey-yellow text-ey-black"
          : "border-transparent text-muted-foreground hover:text-ey-black"
      )}
    >
      {children}
    </button>
  );
}

function CountBadge({ n }: { n: number }) {
  return (
    <span className="ml-1 inline-flex items-center justify-center min-w-[20px] h-5 px-1.5 rounded-full bg-ey-yellow text-ey-black text-[10px] font-bold">
      {n}
    </span>
  );
}

function PendingTab({
  pending,
  busyId,
  onDecide,
}: {
  pending: PendingUser[];
  busyId: number | null;
  onDecide: (id: number, kind: "approve" | "reject") => void;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">Awaiting approval</CardTitle>
        <CardDescription>
          {pending.length === 0
            ? "No pending requests right now."
            : `${pending.length} verified user${pending.length === 1 ? "" : "s"} ready for review.`}
        </CardDescription>
      </CardHeader>
      <CardContent>
        {pending.length > 0 && (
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
                    <Button size="sm" variant="outline" disabled={busyId === u.id} onClick={() => onDecide(u.id, "reject")}>
                      Reject
                    </Button>
                    <Button size="sm" disabled={busyId === u.id} onClick={() => onDecide(u.id, "approve")}>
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
  );
}

function AllUsersTab({
  users,
  meId,
  busyId,
  onAction,
}: {
  users: AdminUser[];
  meId: number;
  busyId: number | null;
  onAction: (id: number, kind: "approve" | "block" | "unblock" | "delete") => void;
}) {
  return (
    <Card>
      <CardHeader>
        <CardTitle className="text-base">All accounts</CardTitle>
        <CardDescription>
          The complete user directory. Block users to revoke access without
          deleting; delete to permanently remove. You can&rsquo;t act on
          your own account.
        </CardDescription>
      </CardHeader>
      <CardContent className="overflow-x-auto">
        <table className="w-full text-sm">
          <thead className="text-left">
            <tr className="text-xs uppercase tracking-wide text-muted-foreground border-b">
              <th className="py-2 pr-4">Email</th>
              <th className="py-2 pr-4">Role</th>
              <th className="py-2 pr-4">Status</th>
              <th className="py-2 pr-4">Last sign-in</th>
              <th className="py-2 text-right">Actions</th>
            </tr>
          </thead>
          <tbody>
            {users.map((u) => {
              const isMe = u.id === meId;
              const busy = busyId === u.id;
              return (
                <tr key={u.id} className="border-b last:border-b-0">
                  <td className="py-3 pr-4">
                    <div className="font-medium text-ey-black">{u.email}</div>
                    {!u.email_verified && (
                      <div className="text-[10px] text-amber-700 mt-0.5">unverified email</div>
                    )}
                    {isMe && (
                      <div className="text-[10px] text-muted-foreground mt-0.5">(that&rsquo;s you)</div>
                    )}
                  </td>
                  <td className="py-3 pr-4">
                    <RolePill role={u.role} />
                  </td>
                  <td className="py-3 pr-4">
                    <StatusPill status={u.status} />
                  </td>
                  <td className="py-3 pr-4 text-muted-foreground text-xs">
                    {u.last_login_at ? new Date(u.last_login_at).toLocaleDateString() : "never"}
                  </td>
                  <td className="py-3 text-right space-x-2 whitespace-nowrap">
                    {!isMe && u.status === "pending" && (
                      <Button size="sm" disabled={busy} onClick={() => onAction(u.id, "approve")}>
                        Approve
                      </Button>
                    )}
                    {!isMe && u.status === "approved" && (
                      <Button size="sm" variant="outline" disabled={busy} onClick={() => onAction(u.id, "block")}>
                        Block
                      </Button>
                    )}
                    {!isMe && u.status === "blocked" && (
                      <Button size="sm" disabled={busy} onClick={() => onAction(u.id, "unblock")}>
                        Unblock
                      </Button>
                    )}
                    {!isMe && (
                      <Button
                        size="sm"
                        variant="outline"
                        disabled={busy}
                        onClick={() => onAction(u.id, "delete")}
                        className="text-destructive border-destructive/40 hover:bg-destructive/5"
                      >
                        Delete
                      </Button>
                    )}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </CardContent>
    </Card>
  );
}

function RolePill({ role }: { role: AdminUser["role"] }) {
  return (
    <span
      className={cn(
        "inline-block px-2 py-0.5 rounded text-[10px] font-semibold uppercase tracking-wider",
        role === "admin" ? "bg-ey-yellow text-ey-black" : "bg-ey-grey-100 text-ey-grey-700"
      )}
    >
      {role}
    </span>
  );
}

function StatusPill({ status }: { status: AdminUser["status"] }) {
  const styles: Record<AdminUser["status"], string> = {
    approved: "bg-emerald-100 text-emerald-800",
    pending: "bg-amber-100 text-amber-800",
    rejected: "bg-red-100 text-red-800",
    blocked: "bg-red-100 text-red-800",
  };
  return (
    <span
      className={cn(
        "inline-block px-2 py-0.5 rounded text-[10px] font-semibold uppercase tracking-wider",
        styles[status]
      )}
    >
      {status}
    </span>
  );
}
