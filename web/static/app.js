(() => {
  "use strict";

  const state = {
    tab: "dashboard",
    subtab: "subscriptions",
    logFilter: "ALL",
    logSearch: "",
    logs: [],
    lastLogId: 0,
    results: { accounts: [], subscriptions: [], good: [] },
    rawConfig: {},
    revealSecrets: false,
    wasRunning: false,
    sse: null,
  };

  const TAB_TITLES = {
    dashboard: "控制台概览",
    results: "产物与台账",
    config: "配置与资源池",
    cipher: "协议加解密工具",
  };

  const MODE_LABELS = {
    idle: "空闲",
    dry_run: "Dry-Run 预检",
    debug: "单账号调试",
    batch: "批量注册",
    verify: "回登校验",
    dedupe: "台账去重",
  };

  const $ = (sel) => document.querySelector(sel);
  const $$ = (sel) => Array.from(document.querySelectorAll(sel));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, kind = "ok") {
    const box = $("#toast-container");
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      setTimeout(() => el.remove(), 220);
    }, 3200);
  }

  async function api(path, options = {}) {
    const res = await fetch(path, {
      headers: { "Content-Type": "application/json", ...(options.headers || {}) },
      ...options,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      throw new Error(data.error || `HTTP ${res.status}`);
    }
    return data;
  }

  async function copyText(text, label = "内容") {
    try {
      await navigator.clipboard.writeText(text);
      toast(`已复制${label}`);
    } catch {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(`已复制${label}`);
    }
  }

  function maskUrlToken(url) {
    if (state.revealSecrets) return url;
    return String(url).replace(/(token=)([A-Za-z0-9]{4})[A-Za-z0-9]+/i, "$1$2••••••••");
  }

  function maskPassword(pwd) {
    if (state.revealSecrets) return pwd;
    if (!pwd) return "";
    return pwd.slice(0, 2) + "••••••••";
  }

  function formatBytes(bytes) {
    const n = Number(bytes || 0);
    if (!n) return "-";
    const gb = n / (1024 ** 3);
    if (gb >= 1) return `${gb.toFixed(gb >= 100 ? 0 : 1)} GB`;
    return `${(n / (1024 ** 2)).toFixed(0)} MB`;
  }

  function formatUnix(ts) {
    const n = Number(ts || 0);
    if (!n) return "永久/未知";
    const d = new Date(n * 1000);
    if (Number.isNaN(d.getTime())) return String(ts);
    const pad = (v) => String(v).padStart(2, "0");
    return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
  }

  // ------------------------------------------------------------------
  // Navigation
  // ------------------------------------------------------------------
  function switchTab(tab) {
    state.tab = tab;
    $("#page-title").textContent = TAB_TITLES[tab] || "控制台";
    $$(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    $$(".tab-panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    if (tab === "results") loadResults();
    if (tab === "config") {
      loadConfig();
      loadPools();
    }
  }

  $$(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  $$(".subtab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.subtab = btn.dataset.subtab;
      $$(".subtab").forEach((b) => b.classList.toggle("active", b.dataset.subtab === state.subtab));
      $$(".subpanel").forEach((p) => p.classList.toggle("active", p.id === `subpanel-${state.subtab}`));
    });
  });

  // ------------------------------------------------------------------
  // Overview & Task Status
  // ------------------------------------------------------------------
  async function loadOverview() {
    try {
      const data = await api("/api/overview");
      const c = data.counts || {};
      $("#kpi-accounts").textContent = c.accounts ?? 0;
      $("#kpi-subscriptions").textContent = c.subscriptions ?? 0;
      $("#kpi-good").textContent = c.good ?? 0;
      $("#kpi-emails").textContent = c.email_pool ?? 0;
      $("#kpi-proxies").textContent = c.proxy_pool ?? 0;
      $("#nav-sub-count").textContent = c.subscriptions ?? 0;

      const cs = data.config_summary || {};
      $("#side-mail-provider").textContent = cs.mail_provider || "-";
      $("#side-proxy-mode").textContent = cs.proxy_mode || "-";
      $("#side-plan-id").textContent = cs.plan_id ? `#${cs.plan_id}` : "-";
      $("#side-coupon").textContent = cs.coupon_code || "(无)";

      const cfgPill = $("#config-status-pill");
      if (cs.config_valid) {
        cfgPill.className = "pill pill-ok";
        cfgPill.textContent = "配置有效";
        cfgPill.title = cs.config_path || "";
      } else {
        cfgPill.className = "pill pill-err";
        cfgPill.textContent = "配置需修复";
        cfgPill.title = cs.config_error || "配置无效";
      }

      $("#verbose-toggle").checked = Boolean(data.verbose);

      const t = data.task || {};
      const st = t.stats || {};
      $("#stat-ok").textContent = st.ok ?? 0;
      $("#stat-partial").textContent = st.partial ?? 0;
      $("#stat-failed").textContent = st.failed ?? 0;
      $("#stat-dead").textContent = st.dead ?? 0;
      $("#stat-attempts").textContent = st.attempts ?? 0;
      $("#stat-rotation").textContent = st.rotation ?? 0;
      $("#stat-elapsed").textContent = `${Number(st.elapsed || 0).toFixed(1)}s`;

      const pill = $("#task-status-pill");
      const modeLabel = MODE_LABELS[t.mode] || t.mode || "空闲";
      if (t.running) {
        pill.className = "pill pill-running";
        $("#task-status-text").textContent = `运行中 · ${modeLabel}`;
      } else {
        pill.className = "pill pill-idle";
        $("#task-status-text").textContent = t.finished_at ? `已完成 · ${modeLabel}` : "空闲";
      }

      const metaDesc = t.running
        ? `当前模式: ${modeLabel} · 启动于 ${t.started_at}`
        : t.finished_at
          ? `上次任务: ${modeLabel} · 结束于 ${t.finished_at} (${t.exit_ok ? "成功" : "有失败"})`
          : "尚无运行记录";
      $("#task-meta-desc").textContent = metaDesc;

      const errBanner = $("#task-error-banner");
      if (t.error) {
        errBanner.textContent = t.error;
        errBanner.classList.remove("hidden");
      } else {
        errBanner.classList.add("hidden");
      }

      $("#btn-stop-task").disabled = !t.running;
      $$("[data-task-mode]").forEach((btn) => {
        btn.disabled = Boolean(t.running);
      });

      if (state.wasRunning && !t.running) {
        // 任务刚结束，自动刷新产物列表
        loadResults();
      }
      state.wasRunning = Boolean(t.running);
    } catch (err) {
      console.error("loadOverview failed:", err);
    }
  }

  $$("[data-task-mode]").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const mode = btn.dataset.taskMode;
      const payload = {
        mode,
        concurrency: Number($("#run-concurrency").value || 1),
        count: Number($("#run-count").value || 0),
        debug_email: $("#run-debug-email").value.trim(),
        verbose: $("#verbose-toggle").checked,
      };
      try {
        await api("/api/task/start", { method: "POST", body: JSON.stringify(payload) });
        toast(`已启动任务：${MODE_LABELS[mode] || mode}`);
        loadOverview();
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  $("#btn-stop-task").addEventListener("click", async () => {
    try {
      await api("/api/task/stop", { method: "POST", body: "{}" });
      toast("已发送停止信号");
      loadOverview();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#verbose-toggle").addEventListener("change", async (e) => {
    try {
      await api("/api/verbose", {
        method: "POST",
        body: JSON.stringify({ verbose: e.target.checked }),
      });
      toast(`DEBUG 日志已${e.target.checked ? "开启" : "关闭"}`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-refresh-all").addEventListener("click", () => {
    loadOverview();
    if (state.tab === "results") loadResults();
    if (state.tab === "config") {
      loadConfig();
      loadPools();
    }
    toast("数据已刷新");
  });

  // ------------------------------------------------------------------
  // Live Logs (Initial + SSE)
  // ------------------------------------------------------------------
  function matchesLogFilter(entry) {
    if (state.logFilter !== "ALL" && entry.level !== state.logFilter) return false;
    if (state.logSearch) {
      const q = state.logSearch.toLowerCase();
      return (entry.line || entry.message || "").toLowerCase().includes(q);
    }
    return true;
  }

  function createLogNode(entry) {
    const row = document.createElement("div");
    row.className = "log-line";
    row.innerHTML =
      `<span class="log-time">[${esc(entry.time)}]</span>` +
      `<span class="log-lvl lvl-${esc(entry.level)}">${esc(entry.level)}</span>` +
      `<span class="log-msg">${esc(entry.message)}</span>`;
    return row;
  }

  function renderAllLogs() {
    const term = $("#log-terminal");
    term.innerHTML = "";
    const frag = document.createDocumentFragment();
    for (const entry of state.logs) {
      if (matchesLogFilter(entry)) {
        frag.appendChild(createLogNode(entry));
      }
    }
    if (!frag.childNodes.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = "暂无匹配日志";
      term.appendChild(empty);
      return;
    }
    term.appendChild(frag);
    if ($("#log-autoscroll").checked) {
      term.scrollTop = term.scrollHeight;
    }
  }

  function appendLog(entry) {
    if (entry.id <= state.lastLogId) return;
    state.lastLogId = entry.id;
    state.logs.push(entry);
    if (state.logs.length > 800) state.logs.shift();

    if (!matchesLogFilter(entry)) return;
    const term = $("#log-terminal");
    const empty = term.querySelector(".empty-state");
    if (empty) empty.remove();
    term.appendChild(createLogNode(entry));
    if ($("#log-autoscroll").checked) {
      term.scrollTop = term.scrollHeight;
    }
  }

  async function initLogs() {
    try {
      const data = await api("/api/logs");
      state.logs = data.logs || [];
      state.lastLogId = state.logs.length ? state.logs[state.logs.length - 1].id : 0;
      renderAllLogs();
    } catch (err) {
      console.error("initLogs failed:", err);
    }
    connectSSE();
  }

  function connectSSE() {
    if (state.sse) state.sse.close();
    const badge = $("#sse-status");
    const es = new EventSource("/api/logs/stream");
    state.sse = es;

    es.onopen = () => {
      badge.textContent = "SSE 已连接";
      badge.classList.remove("offline");
    };
    es.onmessage = (evt) => {
      try {
        const entry = JSON.parse(evt.data);
        appendLog(entry);
      } catch {
        // ignore
      }
    };
    es.onerror = () => {
      badge.textContent = "SSE 重连中…";
      badge.classList.add("offline");
    };
  }

  $$("#log-level-filters .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.logFilter = chip.dataset.level;
      $$("#log-level-filters .chip").forEach((c) => c.classList.toggle("active", c === chip));
      renderAllLogs();
    });
  });

  $("#log-search").addEventListener("input", (e) => {
    state.logSearch = e.target.value.trim();
    renderAllLogs();
  });

  $("#btn-clear-logs").addEventListener("click", async () => {
    await api("/api/logs/clear", { method: "POST", body: "{}" }).catch(() => {});
    state.logs = [];
    renderAllLogs();
    toast("日志视图已清空");
  });

  // ------------------------------------------------------------------
  // Results & Ledger
  // ------------------------------------------------------------------
  async function loadResults() {
    try {
      const data = await api("/api/results");
      state.results = data;
      $("#cnt-sub").textContent = (data.subscriptions || []).length;
      $("#cnt-acc").textContent = (data.accounts || []).length;
      $("#cnt-good").textContent = (data.good || []).length;
      renderResults();
    } catch (err) {
      toast(`加载产物失败: ${err.message}`, "err");
    }
  }

  function renderResults() {
    const q = ($("#results-search").value || "").trim().toLowerCase();

    // Subscriptions
    const subs = (state.results.subscriptions || []).filter((item) => {
      if (!q) return true;
      return JSON.stringify(item).toLowerCase().includes(q);
    });
    const subBody = $("#tbody-subscriptions");
    if (!subs.length) {
      subBody.innerHTML = `<tr><td colspan="6" class="empty-state">暂无订阅明细记录</td></tr>`;
    } else {
      subBody.innerHTML = subs
        .map((item) => {
          const urls = Array.isArray(item.subscribe_urls) ? item.subscribe_urls : [];
          const urlHtml = urls.length
            ? `<div class="url-stack">${urls
                .map(
                  (u) =>
                    `<div class="url-item">
                      <span class="url-code" title="${esc(maskUrlToken(u))}">${esc(maskUrlToken(u))}</span>
                      <button class="btn btn-ghost btn-sm" data-copy="${esc(u)}">复制</button>
                    </div>`
                )
                .join("")}</div>`
            : `<span class="muted">无</span>`;

          const amt = Number(item.total_amount ?? 0);
          const amtBadge =
            amt === 0
              ? `<span class="tag tag-free">0 元核销</span>`
              : `<span class="tag">¥${(amt / 100).toFixed(2)}</span>`;

          return `<tr>
            <td>
              <div class="mono">${esc(item.email || "-")}</div>
              <div class="muted mono" style="font-size:11px">${esc(maskPassword(item.password || ""))}</div>
            </td>
            <td>
              <div>${esc(item.plan_name || item.plan || `#${item.plan_id || "-"}`)}</div>
              <div class="muted mono" style="font-size:11px">${esc(item.period || "-")} ${item.coupon ? `· 码:${esc(item.coupon)}` : ""}</div>
            </td>
            <td>
              <div class="mono" style="font-size:12px">${esc(item.trade_no || "-")}</div>
              <div style="margin-top:4px">${amtBadge}</div>
            </td>
            <td>
              <div class="mono">${esc(formatBytes(item.transfer_enable))}</div>
              <div class="muted mono" style="font-size:11px">到期: ${esc(formatUnix(item.expired_at))}</div>
            </td>
            <td>${urlHtml}</td>
            <td class="mono muted" style="font-size:12px">${esc(item.saved_at || "-")}</td>
          </tr>`;
        })
        .join("");
    }

    // Accounts
    const accs = (state.results.accounts || []).filter((a) => {
      if (!q) return true;
      return `${a.email} ${a.password}`.toLowerCase().includes(q);
    });
    const accBody = $("#tbody-accounts");
    if (!accs.length) {
      accBody.innerHTML = `<tr><td colspan="4" class="empty-state">暂无台账账号（results/accounts.txt）</td></tr>`;
    } else {
      accBody.innerHTML = accs
        .map(
          (a, i) => `<tr>
            <td class="mono muted">${i + 1}</td>
            <td class="mono">${esc(a.email)}</td>
            <td class="mono">${esc(maskPassword(a.password))}</td>
            <td>
              <button class="btn btn-ghost btn-sm" data-copy="${esc(`${a.email}----${a.password}`)}">复制账密</button>
            </td>
          </tr>`
        )
        .join("");
    }

    // Good links
    const goods = (state.results.good || []).filter((g) => !q || g.toLowerCase().includes(q));
    const goodBox = $("#good-list");
    if (!goods.length) {
      goodBox.innerHTML = `<div class="empty-state">暂无有效订阅记录（results/good.txt）</div>`;
    } else {
      goodBox.innerHTML = goods
        .map(
          (g) => `<div class="good-row">
            <span>${esc(maskUrlToken(g))}</span>
            <button class="btn btn-ghost btn-sm" data-copy="${esc(g)}">复制</button>
          </div>`
        )
        .join("");
    }
  }

  $("#tab-results").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-copy]");
    if (btn) copyText(btn.dataset.copy, "链接/凭据");
  });

  $("#results-search").addEventListener("input", renderResults);
  $("#reveal-secrets").addEventListener("change", (e) => {
    state.revealSecrets = e.target.checked;
    renderResults();
  });

  $("#btn-copy-all-good").addEventListener("click", () => {
    const list = state.results.good || [];
    if (!list.length) {
      toast("暂无可复制的有效订阅", "err");
      return;
    }
    copyText(list.join("\n"), `全部 ${list.length} 条订阅`);
  });

  // ------------------------------------------------------------------
  // Config & Pools
  // ------------------------------------------------------------------
  function getByPath(obj, path) {
    return path.split(".").reduce((acc, k) => (acc && acc[k] !== undefined ? acc[k] : undefined), obj);
  }

  function setByPath(obj, path, val) {
    const parts = path.split(".");
    let cur = obj;
    for (let i = 0; i < parts.length - 1; i++) {
      if (!cur[parts[i]] || typeof cur[parts[i]] !== "object") cur[parts[i]] = {};
      cur = cur[parts[i]];
    }
    cur[parts[parts.length - 1]] = val;
  }

  function updateImapVisibility() {
    const isImap = $("#cfg-mail-provider").value === "imap";
    $$(".imap-only").forEach((el) => el.classList.toggle("hidden", !isImap));
  }

  async function loadConfig() {
    try {
      const data = await api("/api/config");
      state.rawConfig = structuredClone(data.config || {});
      $("#config-path-label").textContent = data.config_path || "config.json";

      const banner = $("#config-error-banner");
      if (data.error) {
        banner.textContent = data.error;
        banner.classList.remove("hidden");
      } else {
        banner.classList.add("hidden");
      }

      const form = $("#config-form");
      for (const el of form.elements) {
        if (!el.name) continue;
        const val = getByPath(state.rawConfig, el.name);
        if (el.type === "checkbox") {
          el.checked = Boolean(val);
        } else if (el.name === "mail.allowed_suffixes") {
          el.value = Array.isArray(val) ? val.join(", ") : "";
        } else {
          el.value = val ?? "";
        }
      }
      updateImapVisibility();

      // 同步快捷参数默认值
      if (state.rawConfig.run) {
        $("#run-concurrency").value = state.rawConfig.run.concurrency ?? 1;
        $("#run-count").value = state.rawConfig.run.max_count ?? 0;
      }
    } catch (err) {
      toast(`加载配置失败: ${err.message}`, "err");
    }
  }

  $("#cfg-mail-provider").addEventListener("change", updateImapVisibility);
  $("#btn-reload-config").addEventListener("click", () => {
    loadConfig();
    loadPools();
    toast("已重新加载配置");
  });

  $("#btn-save-config").addEventListener("click", async () => {
    const payload = structuredClone(state.rawConfig || {});
    const form = $("#config-form");
    const numIntFields = new Set([
      "site.plan_id",
      "mail.max_wait",
      "mail.port",
      "proxy.max_rotations",
      "run.concurrency",
      "run.max_count",
      "run.target_keys",
      "run.max_retries",
      "password_length",
    ]);
    const numFloatFields = new Set(["mail.poll_interval", "run.delay_between", "run.backoff", "run.request_timeout"]);

    for (const el of form.elements) {
      if (!el.name) continue;
      let val;
      if (el.type === "checkbox") {
        val = el.checked;
      } else if (el.name === "mail.allowed_suffixes") {
        val = el.value
          .split(/[,\n]/)
          .map((s) => s.trim())
          .filter(Boolean);
      } else if (numIntFields.has(el.name)) {
        val = el.value === "" ? 0 : parseInt(el.value, 10);
      } else if (numFloatFields.has(el.name)) {
        val = el.value === "" ? 0 : parseFloat(el.value);
      } else {
        val = el.value;
      }
      setByPath(payload, el.name, val);
    }

    try {
      const res = await api("/api/config", {
        method: "POST",
        body: JSON.stringify({ config: payload }),
      });
      state.rawConfig = res.config || payload;
      $("#config-error-banner").classList.add("hidden");
      toast("配置校验通过并已保存");
      loadOverview();
      loadPools();
    } catch (err) {
      const banner = $("#config-error-banner");
      banner.textContent = err.message;
      banner.classList.remove("hidden");
      toast(`保存失败: ${err.message}`, "err");
    }
  });

  async function loadPools() {
    try {
      const data = await api("/api/pools");
      $("#pool-emails-path").textContent = `${data.emails.rel_path} (${data.emails.count} 条)`;
      $("#pool-emails-text").value = data.emails.content || "";
      $("#pool-proxies-path").textContent = `${data.proxies.rel_path} (${data.proxies.count} 条)`;
      $("#pool-proxies-text").value = data.proxies.content || "";
    } catch (err) {
      console.error("loadPools failed:", err);
    }
  }

  $("#btn-save-emails").addEventListener("click", async () => {
    try {
      const res = await api("/api/pools", {
        method: "POST",
        body: JSON.stringify({ kind: "emails", content: $("#pool-emails-text").value }),
      });
      $("#pool-emails-path").textContent = `${res.pools.emails.rel_path} (${res.pools.emails.count} 条)`;
      toast(`邮箱池已保存（${res.pools.emails.count} 条）`);
      loadOverview();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  $("#btn-save-proxies").addEventListener("click", async () => {
    try {
      const res = await api("/api/pools", {
        method: "POST",
        body: JSON.stringify({ kind: "proxies", content: $("#pool-proxies-text").value }),
      });
      $("#pool-proxies-path").textContent = `${res.pools.proxies.rel_path} (${res.pools.proxies.count} 条)`;
      toast(`代理池已保存（${res.pools.proxies.count} 条）`);
      loadOverview();
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // ------------------------------------------------------------------
  // Cipher Tool
  // ------------------------------------------------------------------
  async function runCipher(action) {
    const text = $("#cipher-input").value.trim();
    const rounds = parseInt($("#cipher-rounds").value || "10", 10);
    if (!text) {
      toast("请先输入内容", "err");
      return;
    }
    try {
      const res = await api("/api/cipher", {
        method: "POST",
        body: JSON.stringify({ action, text, rounds }),
      });
      $("#cipher-output").value = res.output;
      $("#cipher-meta").textContent = `置换阶: ${res.order} · rounds=${rounds}${res.cancels ? " (恒等退化)" : ""}`;
      toast(action === "decrypt" ? "解密成功" : "加密成功");
    } catch (err) {
      toast(err.message, "err");
    }
  }

  $("#btn-cipher-decrypt").addEventListener("click", () => runCipher("decrypt"));
  $("#btn-cipher-encrypt").addEventListener("click", () => runCipher("encrypt"));
  $("#btn-cipher-sample").addEventListener("click", () => {
    $("#cipher-input").value = JSON.stringify(
      {
        data: {
          plan_id: 8,
          plan_name: "入门精灵球",
          coupon: "幸福蛋",
          total_amount: 0,
          status: 3,
        },
      },
      null,
      2
    );
  });
  $("#btn-cipher-copy").addEventListener("click", () => {
    const out = $("#cipher-output").value;
    if (!out) return toast("输出为空", "err");
    copyText(out, "加解密结果");
  });
  $("#btn-cipher-swap").addEventListener("click", () => {
    const inp = $("#cipher-input");
    const out = $("#cipher-output");
    const tmp = inp.value;
    inp.value = out.value;
    out.value = tmp;
  });

  // ------------------------------------------------------------------
  // Bootstrap
  // ------------------------------------------------------------------
  loadOverview();
  loadConfig();
  loadResults();
  initLogs();
  setInterval(loadOverview, 2500);
})();
