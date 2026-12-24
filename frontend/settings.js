/* Modular System Settings, Network Mode, Storage Maintenance, SQLite Hot Backup & Masked LLM Config */
(() => {
  const by = (id) => document.getElementById(id);

  function renderBackupList(backups, backupDir) {
    if (by("backup-dir-hint") && backupDir) {
      by("backup-dir-hint").textContent = `备份目录：${backupDir}`;
    }
    const box = by("backup-list");
    if (!box) return;
    if (!backups || !backups.length) {
      box.innerHTML = `<div class="muted">暂无历史备份快照，点击上方「立即热备份并生成快照」即可创建。</div>`;
      return;
    }
    box.innerHTML = backups
      .map(
        (b) => `<div class="backup-row">
          <div>
            <b>${escapeHtml(b.filename)}</b>
            <span class="muted" style="margin-left:8px;">${b.size_kb} KB · ${escapeHtml(String(b.created_at || "").slice(0, 19).replace("T", " "))}</span>
          </div>
          <div style="display:flex;gap:6px;align-items:center;">
            <a class="btn btn-secondary btn-xs" href="/api/system/backups/download/${encodeURIComponent(b.filename)}" download>⬇ 下载</a>
            <button class="btn btn-secondary btn-xs btn-bak-del" data-file="${escapeHtml(b.filename)}" type="button">删除</button>
          </div>
        </div>`,
      )
      .join("");
  }

  async function loadSystemOverview() {
    try {
      const res = await fetch("/api/system/overview");
      if (!res.ok) return;
      const data = await res.json();

      const sched = data.scheduler || {};
      if (by("sched-interface")) by("sched-interface").checked = Boolean(sched.interface_only);
      if (by("sched-enabled")) by("sched-enabled").checked = Boolean(sched.enabled);
      if (by("sched-time") && sched.run_time) by("sched-time").value = sched.run_time;
      if (by("sched-weekdays")) by("sched-weekdays").checked = sched.weekdays_only !== false;
      const tasks = sched.tasks || {};
      if (by("st-sentiment")) by("st-sentiment").checked = tasks.sentiment !== false;
      if (by("st-settle")) by("st-settle").checked = tasks.settle_review !== false;
      if (by("st-meta")) by("st-meta").checked = tasks.meta_evolve !== false;
      if (by("st-daily")) by("st-daily").checked = Boolean(tasks.daily_evolution);
      if (by("st-quality")) by("st-quality").checked = Boolean(tasks.market_quality);
      if (by("st-shadow")) by("st-shadow").checked = Boolean(tasks.shadow_forward);
      if (by("st-comparison")) by("st-comparison").checked = Boolean(tasks.strategy_comparison);
      if (by("st-mtm")) by("st-mtm").checked = tasks.paper_mtm !== false;
      if (by("st-monitor")) by("st-monitor").checked = tasks.monitor_scan !== false;
      if (by("st-backup")) by("st-backup").checked = tasks.auto_backup !== false;
      window.evolutionView?.configure(sched);
      if (typeof renderSchedulerSummary === "function") renderSchedulerSummary(sched);

      if (by("opt-network-mode") && data.network_mode) {
        by("opt-network-mode").value = data.network_mode;
      }
      renderBackupList(data.backups || [], data.backup_dir || "");

      const llm = data.llm_config || {};
      const sel = by("llm-default-model");
      if (sel && llm.default_model) {
        if (![...sel.options].some((o) => o.value === llm.default_model)) {
          const opt = document.createElement("option");
          opt.value = llm.default_model;
          opt.textContent = llm.default_model;
          sel.appendChild(opt);
        }
        sel.value = llm.default_model;
      }
      const provs = llm.providers || {};
      const mapField = [
        ["llm-deepseek-key", provs.deepseek],
        ["llm-openai-key", provs.openai],
        ["llm-anthropic-key", provs.anthropic],
        ["llm-google-key", provs.google],
        ["llm-openrouter-key", provs.openrouter],
      ];
      for (const [id, info] of mapField) {
        const inp = by(id);
        if (!inp) continue;
        inp.placeholder = info?.configured
          ? `已配置 (${info.masked})，留空保持不变`
          : "未配置，可输入新 API Key";
      }
      const compat = llm.openai_compatible || {};
      if (by("llm-compat-url")) by("llm-compat-url").value = compat.baseURL || "";
      if (by("llm-compat-key")) {
        by("llm-compat-key").placeholder = compat.configured
          ? `已配置 (${compat.masked})，留空保持不变`
          : "未配置，可输入兼容接口 Key";
      }
    } catch {
      // ignore transient overview error
    }
  }

  async function saveSchedulerSettings() {
    const extra = window.evolutionView?.settings();
    if (!extra) return;
    const btn = by("btn-sched-save");
    btn.disabled = true;
    try {
      const res = await fetch("/api/system/scheduler", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...extra,
          enabled: Boolean(by("sched-enabled")?.checked),
          interface_only: Boolean(by("sched-interface")?.checked),
          run_time: by("sched-time")?.value || "15:15",
          weekdays_only: Boolean(by("sched-weekdays")?.checked),
          tasks: {
            sentiment: Boolean(by("st-sentiment")?.checked),
            settle_review: Boolean(by("st-settle")?.checked),
            meta_evolve: Boolean(by("st-meta")?.checked),
            daily_evolution: Boolean(by("st-daily")?.checked),
            market_quality: Boolean(by("st-quality")?.checked),
            shadow_forward: Boolean(by("st-shadow")?.checked),
            strategy_comparison: Boolean(by("st-comparison")?.checked),
            paper_mtm: Boolean(by("st-mtm")?.checked),
            monitor_scan: Boolean(by("st-monitor")?.checked),
            auto_backup: Boolean(by("st-backup")?.checked),
          },
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "保存失败");
      window.evolutionView?.configure(data.scheduler);
      if (typeof renderSchedulerSummary === "function") renderSchedulerSummary(data.scheduler);
      if (typeof loadResearchStatus === "function") loadResearchStatus();
    } catch (err) {
      if (by("sched-last-summary")) by("sched-last-summary").textContent = `保存失败: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  }

  async function runSchedulerNow() {
    if (window.evolutionView?.usesFull()) return window.evolutionView.start();
    const btn = by("btn-sched-run");
    btn.disabled = true;
    btn.textContent = "⏳ 闭环执行中...";
    try {
      const res = await fetch("/api/system/scheduler/run-now", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "执行失败");
      if (typeof renderSchedulerSummary === "function") renderSchedulerSummary(data.scheduler);
      if (typeof loadResearchStatus === "function") loadResearchStatus();
      await Promise.allSettled([
        loadSystemOverview(),
        typeof refreshDashboardAll === "function" ? refreshDashboardAll() : Promise.resolve(),
      ]);
    } catch (err) {
      if (by("sched-last-summary")) by("sched-last-summary").textContent = `执行失败: ${err.message}`;
    } finally {
      btn.disabled = false;
      btn.textContent = "▶ 立即执行一次盘后闭环";
    }
  }

  async function saveNetworkMode() {
    const sel = by("opt-network-mode");
    const statusEl = by("network-mode-status");
    if (!sel) return;
    const mode = sel.value;
    if (statusEl) statusEl.textContent = "正在切换网络路由...";
    try {
      const res = await fetch("/api/system/network-mode", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ mode }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "切换失败");
      const labels = {
        auto: "智能自动（国内外均衡）",
        overseas_proxy: "海外代理优先（跳过国内超时，直连 Yahoo/TradingView）",
        domestic: "国内直连优先（腾讯/新浪/东财）",
      };
      if (statusEl) statusEl.textContent = `✓ 已切换：${labels[data.network_mode] || data.network_mode}`;
    } catch (err) {
      if (statusEl) statusEl.textContent = `切换失败: ${err.message}`;
    }
  }

  async function pruneStorageNow() {
    const btn = by("btn-storage-prune");
    const statusEl = by("backup-status");
    if (btn) btn.disabled = true;
    if (statusEl) statusEl.textContent = "正在清理冗余备份与历史运行日志...";
    try {
      const res = await fetch("/api/system/maintenance/prune", { method: "POST" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "清理失败");
      renderBackupList(data.backups || []);
      if (statusEl) {
        statusEl.textContent = `✓ 已清理备份 ${data.removed_backups} 份（释放 ${data.reclaimed_kb} KB）、过期盘中日志 ${data.pruned_intraday_runs} 条`;
      }
    } catch (err) {
      if (statusEl) statusEl.textContent = `清理失败: ${err.message}`;
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function createBackupNow() {
    const btn = by("btn-backup-now");
    const statusEl = by("backup-status");
    btn.disabled = true;
    btn.textContent = "⏳ 正在热备份...";
    try {
      const res = await fetch("/api/system/backups", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tag: "manual" }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "备份失败");
      renderBackupList(data.backups || []);
      if (statusEl) statusEl.textContent = `✓ 已生成 ${data.backup?.filename} (${data.backup?.size_kb} KB)`;
    } catch (err) {
      if (statusEl) statusEl.textContent = `备份失败: ${err.message}`;
    } finally {
      btn.disabled = false;
      btn.textContent = "💾 立即热备份并生成快照";
    }
  }

  async function deleteBackupFile(filename) {
    const statusEl = by("backup-status");
    try {
      const res = await fetch(`/api/system/backups/${encodeURIComponent(filename)}`, { method: "DELETE" });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "删除失败");
      renderBackupList(data.backups || []);
      if (statusEl) statusEl.textContent = `已删除 ${filename}`;
    } catch (err) {
      if (statusEl) statusEl.textContent = `删除失败: ${err.message}`;
    }
  }

  async function saveLlmSettings() {
    const btn = by("btn-llm-save");
    const statusEl = by("llm-save-status");
    btn.disabled = true;
    if (statusEl) statusEl.textContent = "正在保存...";
    try {
      const providers = {};
      const fieldMap = [
        ["deepseek", "llm-deepseek-key"],
        ["openai", "llm-openai-key"],
        ["anthropic", "llm-anthropic-key"],
        ["google", "llm-google-key"],
        ["openrouter", "llm-openrouter-key"],
      ];
      for (const [k, id] of fieldMap) {
        const val = (by(id)?.value || "").trim();
        if (val) providers[k] = val;
      }
      const compatUrl = (by("llm-compat-url")?.value || "").trim();
      const compatKey = (by("llm-compat-key")?.value || "").trim();
      const openai_compatible = {};
      if (compatUrl) openai_compatible.baseURL = compatUrl;
      if (compatKey) openai_compatible.api_key = compatKey;

      const res = await fetch("/api/system/llm-config", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          default_model: by("llm-default-model")?.value || null,
          providers,
          openai_compatible,
        }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "保存失败");

      for (const [, id] of fieldMap) {
        if (by(id)) by(id).value = "";
      }
      if (by("llm-compat-key")) by("llm-compat-key").value = "";
      if (statusEl) statusEl.textContent = `✓ 配置已保存（默认模型：${data.llm_config?.default_model || ""}）`;
      await Promise.allSettled([
        loadSystemOverview(),
        typeof loadHealth === "function" ? loadHealth() : Promise.resolve(),
      ]);
    } catch (err) {
      if (statusEl) statusEl.textContent = `保存失败: ${err.message}`;
    } finally {
      btn.disabled = false;
    }
  }

  function init() {
    by("btn-sched-save")?.addEventListener("click", saveSchedulerSettings);
    by("btn-sched-run")?.addEventListener("click", runSchedulerNow);
    by("opt-network-mode")?.addEventListener("change", saveNetworkMode);
    by("btn-storage-prune")?.addEventListener("click", pruneStorageNow);
    by("btn-backup-now")?.addEventListener("click", createBackupNow);
    by("backup-list")?.addEventListener("click", (e) => {
      const del = e.target.closest(".btn-bak-del");
      if (del && del.dataset.file) {
        deleteBackupFile(del.dataset.file);
      }
    });
    by("btn-llm-save")?.addEventListener("click", saveLlmSettings);
  }

  window.systemSettings = { init, loadOverview: loadSystemOverview, renderBackupList };
})();
