(() => {
  const panelId = "nine-router-quota-protection";
  if (document.getElementById(panelId)) return;
  const page = "/dashboard/quota";
  const api = "/_nine-router-quota-protection/settings";
  let panel;
  let stopPolling;

  async function settingsRequest(options = {}) {
    const response = await fetch(api, { cache: "no-store", ...options });
    const data = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(data.error || "Quota guard is unavailable.");
    return data;
  }

  function mount(container) {
    panel = document.createElement("section");
    panel.id = panelId;
    panel.className = "glass-panel";
    panel.setAttribute("aria-labelledby", "nine-router-quota-title");
    panel.innerHTML = `
      <form>
        <div class="qg-header">
          <span class="material-symbols-outlined qg-icon lg-inset" aria-hidden="true">shield</span>
          <div class="qg-copy">
            <h2 id="nine-router-quota-title">Automatic quota protection</h2>
            <p>Pause Codex accounts at the minimum remaining quota and resume them when quota recovers.</p>
          </div>
          <input type="checkbox" class="qg-switch lg-inset" role="switch" aria-label="Automatic quota protection" disabled>
        </div>
        <div class="qg-global qg-windows" hidden>
          <div class="qg-section-title">Global limits</div>
          <label>5h minimum remaining
            <span class="qg-field lg-inset">
              <input name="session" type="number" min="1" max="99" step="1" required inputmode="numeric">
              <span aria-hidden="true">%</span>
            </span>
          </label>
          <label>Weekly minimum remaining
            <span class="qg-field lg-inset">
              <input name="weekly" type="number" min="1" max="99" step="1" required inputmode="numeric">
              <span aria-hidden="true">%</span>
            </span>
          </label>
        </div>
        <div class="qg-accounts" hidden>
          <div class="qg-accounts-heading">
            <button type="button" class="qg-accounts-toggle" aria-expanded="false" aria-controls="nine-router-quota-accounts-list">
              <span class="qg-accounts-heading-copy">
                <span class="qg-accounts-title">Per-account limits</span>
                <span class="qg-accounts-summary">Loading accounts…</span>
              </span>
              <span class="material-symbols-outlined qg-accounts-chevron" aria-hidden="true">expand_more</span>
            </button>
          </div>
          <div id="nine-router-quota-accounts-list" class="qg-account-list" hidden></div>
          <p class="qg-account-empty" hidden></p>
        </div>
        <div class="qg-footer">
          <p class="qg-status" role="status">Loading quota protection…</p>
          <button type="submit" class="qg-save" hidden disabled>Save</button>
        </div>
      </form>`;
    container.prepend(panel);

    const root = panel;
    const form = root.querySelector("form");
    const toggle = root.querySelector(".qg-switch");
    const global = root.querySelector(".qg-global");
    const accountSection = root.querySelector(".qg-accounts");
    const accountToggle = root.querySelector(".qg-accounts-toggle");
    const accountList = root.querySelector(".qg-account-list");
    const accountSummary = root.querySelector(".qg-accounts-summary");
    const submit = root.querySelector(".qg-save");
    const status = root.querySelector(".qg-status");
    const session = form.elements.session;
    const weekly = form.elements.weekly;
    const rows = new Map();
    const empty = root.querySelector(".qg-account-empty");
    let saved;
    let version;
    let state;
    let dirty = false;
    let saving = false;
    let loading = false;
    let actionError = "";
    let requestGeneration = 0;
    let accountsExpanded = false;

    accountToggle.addEventListener("click", () => {
      accountsExpanded = !accountsExpanded;
      accountToggle.setAttribute("aria-expanded", String(accountsExpanded));
      accountList.hidden = !accountsExpanded;
      root.querySelector(".qg-account-empty").hidden = !accountsExpanded || rows.size > 0;
    });

    function sameSettings(left, right) {
      if (left.enabled !== right.enabled || left.session !== right.session || left.weekly !== right.weekly) return false;
      const entries = Object.entries(left.accountOverrides);
      return entries.length === Object.keys(right.accountOverrides).length && entries.every(([id, value]) => {
        const other = Object.hasOwn(right.accountOverrides, id) && right.accountOverrides[id];
        return other && value.enabled === other.enabled && value.session === other.session && value.weekly === other.weekly;
      });
    }

    function globalLimits() {
      return {
        session: session.validity.valid ? session.valueAsNumber : saved.session,
        weekly: weekly.validity.valid ? weekly.valueAsNumber : saved.weekly,
      };
    }

    function storedOverride(overrides, id) {
      return Object.hasOwn(overrides, id) ? overrides[id] : undefined;
    }

    function nextSettings() {
      const accountOverrides = new Map(Object.entries(saved.accountOverrides));
      for (const [id, row] of rows) {
        const value = row.draft;
        if (value && (value.enabled || value.session !== session.valueAsNumber || value.weekly !== weekly.valueAsNumber)) {
          accountOverrides.set(id, value);
        } else {
          accountOverrides.delete(id);
        }
      }
      return {
        enabled: toggle.checked,
        session: session.valueAsNumber,
        weekly: weekly.valueAsNumber,
        accountOverrides: Object.fromEntries(accountOverrides),
      };
    }

    function syncControls() {
      global.hidden = accountSection.hidden = !saved;
      session.disabled = weekly.disabled = toggle.disabled = !saved || saving;
      for (const row of rows.values()) {
        const custom = row.draft?.enabled === true;
        row.enabled.disabled = saving;
        row.fields.hidden = !custom;
        row.session.disabled = row.weekly.disabled = saving || !custom;
        const limits = custom ? row.draft : globalLimits();
        const accountState = row.account.isActive ? "Active" : row.account.pausedByGuard ? "Paused by protection" : "Disabled manually";
        row.meta.textContent = custom
          ? accountState
          : `${accountState} · Global: 5h ${limits.session}% / weekly ${limits.weekly}%`;
      }
      accountSummary.textContent = state?.error ? "Account list unavailable" : rows.size ? `${rows.size} accounts synced` : state?.checkedAt ? "No Codex OAuth accounts" : "Loading accounts…";
      accountToggle.setAttribute("aria-expanded", String(accountsExpanded));
      accountList.hidden = !accountsExpanded;
      empty.hidden = !accountsExpanded || rows.size > 0;
      empty.textContent = state?.error ? "Account list unavailable" : state?.checkedAt ? "No Codex OAuth accounts" : "Loading accounts…";
      submit.hidden = !dirty && !saving;
      submit.disabled = !dirty || saving;
      submit.textContent = saving ? "Saving…" : "Save";

      if (actionError || dirty) {
        status.textContent = actionError || "Unsaved changes";
      } else if (saved) {
        const parts = [saved.enabled ? "Checks every 30 seconds" : "Off"];
        if (state.paused > 0) parts.push(`${state.paused} paused`);
        if (state.error) parts.push("Router unavailable");
        if (state.unavailable) parts.push(`quota unavailable for ${state.unavailable}`);
        status.textContent = parts.join(" · ");
      }
    }

    function markChanged() {
      if (!saved) return;
      actionError = "";
      dirty = !sameSettings(saved, nextSettings());
      syncControls();
    }

    function makeRow(account) {
      const element = document.createElement("div");
      element.className = "qg-account";
      element.dataset.id = account.id;
      element.innerHTML = `
        <div class="qg-account-main">
          <div class="qg-account-name"></div>
          <div class="qg-account-meta"></div>
        </div>
        <label class="qg-account-toggle">
          <input type="checkbox" data-field="enabled">
          <span>Custom limits</span>
        </label>
        <div class="qg-account-fields" hidden>
          <label>5h
            <span class="qg-field lg-inset"><input data-field="session" type="number" min="1" max="99" step="1" required inputmode="numeric"><span aria-hidden="true">%</span></span>
          </label>
          <label>Weekly
            <span class="qg-field lg-inset"><input data-field="weekly" type="number" min="1" max="99" step="1" required inputmode="numeric"><span aria-hidden="true">%</span></span>
          </label>
        </div>`;
      const row = {
        element,
        name: element.querySelector(".qg-account-name"),
        meta: element.querySelector(".qg-account-meta"),
        enabled: element.querySelector("[data-field=enabled]"),
        session: element.querySelector("[data-field=session]"),
        weekly: element.querySelector("[data-field=weekly]"),
        fields: element.querySelector(".qg-account-fields"),
      };
      row.enabled.addEventListener("change", () => {
        const limits = globalLimits();
        row.draft = {
          enabled: row.enabled.checked,
          session: row.session.validity.valid && row.session.value ? row.session.valueAsNumber : limits.session,
          weekly: row.weekly.validity.valid && row.weekly.value ? row.weekly.valueAsNumber : limits.weekly,
        };
        row.session.value = row.draft.session;
        row.weekly.value = row.draft.weekly;
        markChanged();
      });
      for (const key of ["session", "weekly"]) {
        row[key].addEventListener("input", () => {
          row.draft[key] = row[key].valueAsNumber;
          markChanged();
        });
      }
      accountList.append(element);
      return row;
    }

    function renderAccounts(accounts, applySaved) {
      const ids = new Set(accounts.map((account) => account.id));
      for (const [id, row] of rows) {
        if (!ids.has(id)) {
          row.element.remove();
          rows.delete(id);
        }
      }
      for (const account of accounts) {
        const existing = rows.get(account.id);
        const row = existing || makeRow(account);
        rows.set(account.id, row);
        row.account = account;
        const name = account.name || "Unnamed account";
        row.name.textContent = row.name.title = name;
        row.enabled.setAttribute("aria-label", `Custom limits for ${name}`);
        row.session.setAttribute("aria-label", `5h minimum remaining for ${name}`);
        row.weekly.setAttribute("aria-label", `Weekly minimum remaining for ${name}`);
        if (applySaved || !existing) {
          const value = storedOverride(saved.accountOverrides, account.id);
          row.draft = value ? { ...value } : undefined;
          row.enabled.checked = value?.enabled === true;
          row.session.value = value?.session ?? "";
          row.weekly.value = value?.weekly ?? "";
        }
      }
    }

    function show(result, applyInputs) {
      state = result.status;
      if (applyInputs) {
        saved = result.settings;
        version = result.version;
        toggle.checked = saved.enabled;
        session.value = saved.session;
        weekly.value = saved.weekly;
      } else if (!state.error && state.checkedAt) {
        // Deleting an account can prune its saved override while another row is being edited.
        const ids = new Set(state.accounts.map(({ id }) => id));
        const retained = Object.entries(saved.accountOverrides).filter(([id]) => ids.has(id));
        if (sameSettings({ ...saved, accountOverrides: Object.fromEntries(retained) }, result.settings)) {
          saved = result.settings;
          version = result.version;
        }
      }
      renderAccounts(state.accounts, applyInputs);
      dirty = !sameSettings(saved, nextSettings());
      syncControls();
    }

    for (const input of [toggle, session, weekly]) input.addEventListener("input", markChanged);

    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!dirty || saving) return;
      const next = nextSettings();
      saving = true;
      requestGeneration += 1;
      actionError = "";
      syncControls();
      try {
        const result = await settingsRequest({
          method: "PUT",
          headers: { "Content-Type": "application/json", "If-Match": `"${version}"` },
          body: JSON.stringify(next),
        });
        show(result, true);
      } catch (error) {
        actionError = error.message;
      } finally {
        saving = false;
        syncControls();
      }
    });

    async function refresh() {
      if (saving || loading || !root.isConnected) return;
      loading = true;
      const generation = requestGeneration;
      try {
        const result = await settingsRequest();
        if (generation === requestGeneration) {
          if (!dirty) actionError = "";
          show(result, !dirty);
        }
      } catch (error) {
        if (generation === requestGeneration && !dirty) {
          actionError = error.message;
          syncControls();
        }
      } finally {
        loading = false;
      }
    }

    const timer = setInterval(refresh, 15000);
    stopPolling = () => clearInterval(timer);
    void refresh();
  }

  function syncPage() {
    const isQuota = location.pathname.replace(/\/$/, "") === page;
    if (panel && (!isQuota || !panel.isConnected)) {
      panel.remove();
      stopPolling();
      panel = undefined;
    }
    if (!isQuota || panel) return;
    const container = document.querySelector("main .lg-scroll-region > div");
    if (container) mount(container);
  }

  let pending = false;
  function scheduleSync() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => {
      pending = false;
      syncPage();
    });
  }
  new MutationObserver(scheduleSync).observe(document.body, { childList: true, subtree: true });
  addEventListener("popstate", scheduleSync);
  syncPage();
})();
