import { useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";
import { getUsers, makeAdmin, removeAdmin } from "../../api/adminApi.js";
import GeneralDialog from "../modals/GeneralDialog";
import { Picture } from "../sidebar/ProfilePicture";
import { ErrorBox, Notice, SearchBox } from "./AdminUi.jsx";

// Accounts -> Admins (/admin/admins): every account, and making one an admin (auth.users.is_superuser)
// or a normal user again (GET /admin/users, PUT and DELETE /admin/users/{id}/admin). Built like
// Submissions: tabs, the search box and the orange-heading table.

const TABS = [
  { id: "admins", label: "Admins" },
  { id: "all", label: "All users" },
];

const joined = (value) => (value
  ? new Date(value).toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" })
  : "—");

const matches = (user, search) => {
  const words = search.trim().toLowerCase();
  return !words || `${user.username} ${user.email}`.toLowerCase().includes(words);
};

function RolePill({ user }) {
  if (user.is_superuser) return <span className="admin-pill is-info">Admin</span>;
  if (!user.is_verified) return <span className="admin-pill is-danger">Email not verified</span>;
  return <span className="admin-pill is-neutral">User</span>;
}

function RowAction({ user, onAsk }) {
  // Your own row has no button: an admin cannot remove their own admin rights
  if (user.is_you) return null;
  if (user.is_superuser) {
    return <button type="button" className="admin-btn admin-btn-reject" onClick={() => onAsk(user, false)}>Remove admin</button>;
  }
  return (
    <button
      type="button" className="admin-btn admin-btn-primary" disabled={!user.is_verified}
      title={user.is_verified ? undefined : "This account has not verified its email, so it cannot log in yet."}
      onClick={() => onAsk(user, true)}
    >
      Make admin
    </button>
  );
}

export default function AdminUsers() {
  const [params, setParams] = useSearchParams();
  const tab = params.get("tab") === "all" ? "all" : "admins";
  const [users, setUsers] = useState([]);
  const [loadState, setLoadState] = useState("loading");
  const [search, setSearch] = useState("");
  // The open confirm box: { user, toAdmin }, or null
  const [asking, setAsking] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(null);
  const [done, setDone] = useState("");

  useEffect(() => {
    let alive = true;
    getUsers().then(
      (data) => { if (alive) { setUsers(data.users); setLoadState("ready"); } },
      () => { if (alive) setLoadState("error"); },
    );
    return () => { alive = false; };
  }, []);

  const admins = users.filter((user) => user.is_superuser);
  const rows = (tab === "admins" ? admins : users).filter((user) => matches(user, search));
  const counts = { admins: admins.length, all: users.length };

  const openTab = (id) => setParams(id === "admins" ? {} : { tab: id });
  const ask = (user, toAdmin) => {
    setError(null);
    setDone("");
    setAsking({ user, toAdmin });
  };

  const confirm = async () => {
    const { user, toAdmin } = asking;
    setBusy(true);
    try {
      const updated = await (toAdmin ? makeAdmin(user.id) : removeAdmin(user.id));
      setUsers((previous) => previous.map((item) => (item.id === updated.id ? updated : item)));
      setDone(toAdmin ? `${updated.username} is now an admin.` : `${updated.username} is no longer an admin.`);
    } catch (failure) {
      setError(failure);
    } finally {
      setBusy(false);
      setAsking(null);
    }
  };

  return (
    <div className="admin-card admin-panel">
      <h1>Admins</h1>
      <p className="admin-page-intro">
        Make an account an admin from All users. An admin sees only these admin pages: no chat, Register Business
        or Submissions.
      </p>

      <div className="admin-tabs" role="tablist" aria-label="Accounts">
        {TABS.map((item) => (
          <button
            key={item.id} type="button" role="tab" aria-selected={tab === item.id}
            className={`admin-tab${tab === item.id ? " is-active" : ""}`} onClick={() => openTab(item.id)}
          >
            {item.label}
            {loadState === "ready" && <span className="admin-tab-count">{counts[item.id]}</span>}
          </button>
        ))}
      </div>

      <SearchBox
        className="my-6" placeholder="Search name or email" aria-label="Search accounts"
        value={search} onChange={(event) => setSearch(event.target.value)}
      />

      {(error || done) && (
        <div className="mb-4">
          <ErrorBox error={error} />
          <Notice>{done}</Notice>
        </div>
      )}

      <div className="admin-table-wrap">
        <table className="admin-table">
          <thead>
            <tr>
              <th scope="col">User</th>
              <th scope="col">Signs in with</th>
              <th scope="col">Joined</th>
              <th scope="col">Role</th>
              <th scope="col"><span className="sr-only">Action</span></th>
            </tr>
          </thead>
          <tbody>
            {rows.map((user) => (
              <tr key={user.id}>
                <td>
                  <div className="admin-user">
                    <Picture key={user.profile_picture_url || "default"} url={user.profile_picture_url} className="admin-user-picture" />
                    <div className="min-w-0">
                      <span className="admin-row-title">
                        {user.username}
                        {user.is_you && <span className="admin-user-you">You</span>}
                      </span>
                      <span className="admin-row-sub">{user.email}</span>
                    </div>
                  </div>
                </td>
                <td>{user.google_linked ? "Google" : "Email"}</td>
                <td>{joined(user.joined_at)}</td>
                <td><RolePill user={user} /></td>
                <td className="admin-row-action"><RowAction user={user} onAsk={ask} /></td>
              </tr>
            ))}
          </tbody>
        </table>
        {loadState === "loading" && <p className="admin-empty">Loading accounts…</p>}
        {loadState === "error" && <p className="admin-empty">We could not load the accounts. Reload the page to try again.</p>}
        {loadState === "ready" && rows.length === 0 && <p className="admin-empty">No accounts match this search.</p>}
      </div>

      {asking && (asking.toAdmin ? (
        <GeneralDialog
          title={`Make ${asking.user.username} an admin?`}
          description={`${asking.user.email} will see only the admin pages and can no longer use the chat, Register Business or Submissions. Their chats stay saved. You can remove admin rights later.`}
          primaryLabel="Make admin" secondaryLabel="Cancel" busy={busy}
          onPrimary={confirm} onSecondary={() => setAsking(null)}
        />
      ) : (
        <GeneralDialog
          title={`Remove ${asking.user.username}'s admin rights?`}
          description={`${asking.user.email} will no longer open the admin pages and goes back to the chat as a normal user.`}
          primaryLabel="Remove admin" secondaryLabel="Cancel" destructive busy={busy}
          onPrimary={confirm} onSecondary={() => setAsking(null)}
        />
      ))}
    </div>
  );
}
