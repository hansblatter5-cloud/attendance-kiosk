// Shared helpers: authenticated fetch, sign-in overlay, HTML escaping.
const API = {
  get token() { return localStorage.getItem("jwt"); },
  async call(path, opts = {}) {
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    if (this.token) headers.Authorization = "Bearer " + this.token;
    const r = await fetch(path, { ...opts, headers });
    if (r.status === 401) { localStorage.clear(); location.reload(); throw new Error("Session expired"); }
    return r;
  },
  async json(path, opts) {
    const r = await this.call(path, opts);
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof d.detail === "string" ? d.detail : "Request failed");
    return d;
  },
};

const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const logout = () => { localStorage.clear(); location.reload(); };

function requireLogin(roles, onReady) {
  if (API.token && roles.includes(localStorage.getItem("role"))) return onReady();
  const ov = document.createElement("div");
  ov.className = "fixed inset-0 z-50 flex items-center justify-center bg-slate-950/90 p-4";
  ov.innerHTML = `
    <form class="w-full max-w-sm space-y-3 rounded-2xl bg-white p-6 text-slate-900 shadow-xl">
      <h2 class="text-xl font-bold">Sign in</h2>
      <input id="lg-email" type="email" required placeholder="Email" autocomplete="username"
             class="w-full rounded-lg border border-slate-300 p-3">
      <input id="lg-pw" type="password" required placeholder="Password" autocomplete="current-password"
             class="w-full rounded-lg border border-slate-300 p-3">
      <p id="lg-err" class="min-h-5 text-sm text-red-600" role="alert"></p>
      <button class="w-full rounded-lg bg-teal-700 p-3 font-semibold text-white hover:bg-teal-800">Sign in</button>
    </form>`;
  document.body.appendChild(ov);
  ov.querySelector("form").onsubmit = async (e) => {
    e.preventDefault();
    const err = ov.querySelector("#lg-err");
    err.textContent = "";
    try {
      const r = await fetch("/api/auth/login", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: ov.querySelector("#lg-email").value, password: ov.querySelector("#lg-pw").value }),
      });
      const d = await r.json().catch(() => ({}));
      if (!r.ok) throw new Error(d.detail || "Sign-in failed");
      if (!roles.includes(d.role)) throw new Error("This account cannot use this page");
      localStorage.setItem("jwt", d.token);
      localStorage.setItem("role", d.role);
      localStorage.setItem("uid", d.user_id);
      localStorage.setItem("name", d.name);
      ov.remove();
      onReady();
    } catch (ex) { err.textContent = ex.message; }
  };
}
