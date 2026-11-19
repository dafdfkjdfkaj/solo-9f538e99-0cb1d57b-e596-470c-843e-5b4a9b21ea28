(function () {
  "use strict";

  const panel = document.getElementById("run-panel");
  const form = document.getElementById("verify-form");
  const btn = document.getElementById("verify-btn");
  const hint = document.getElementById("verify-hint");
  let polling = false;

  function esc(text) {
    const div = document.createElement("div");
    div.textContent = text == null ? "" : String(text);
    return div.innerHTML;
  }

  function renderRun(run) {
    if (!panel || !run) return;
    panel.style.display = "";
    panel.dataset.runId = run.id;
    panel.dataset.status = run.status;

    const badge = document.getElementById("run-status");
    if (badge) {
      badge.className = "status status-run-" + run.status;
      badge.textContent = run.status;
    }

    const meta = document.getElementById("run-meta");
    if (meta) {
      meta.innerHTML =
        '恢复点 <span class="mono">' + esc(run.point) + "</span>" +
        (run.simulate_missing_wal ? " · 模拟缺档" : "") +
        ' · 开始于 <span class="mono">' + esc(run.started_at) + "</span>";
    }

    const steps = document.getElementById("run-steps");
    if (steps) {
      steps.innerHTML = (run.steps || [])
        .map(function (st) {
          return '<li><span class="mono small">' + esc(st.ts) + "</span> " + esc(st.text) + "</li>";
        })
        .join("");
    }

    const result = document.getElementById("run-result");
    if (result && run.status !== "running") {
      const ok = run.status === "passed";
      const r = run.result || {};
      let html =
        '<section class="verdict ' + (ok ? "verdict-ok" : "verdict-bad") + '">' +
        "<h3>" + (ok ? "通过" : "未通过") + "</h3>";
      if (run.reason) html += '<p class="verdict-text">' + esc(run.reason) + "</p>";
      if (run.result) {
        html +=
          '<dl class="kv">' +
          "<dt>演练计数</dt><dd class=\"mono\">" +
          (r.count == null ? "—" : esc(r.count)) +
          "（该点应有 " + esc(r.expected_count) + "）</dd>" +
          "<dt>实际重放位置</dt><dd class=\"mono\">" + esc(r.replay_lsn || "—") + "</dd>" +
          "<dt>恢复点 LSN</dt><dd class=\"mono\">" + esc(r.point_lsn || "—") + "</dd>" +
          "<dt>停在恢复点</dt><dd>" + (r.paused ? "是（恢复已暂停于目标点）" : "否") + "</dd>" +
          "</dl>";
        if (r.log_excerpt) {
          html +=
            '<details class="logex"><summary>临时实例日志（末尾）</summary><pre class="mono">' +
            esc(r.log_excerpt) + "</pre></details>";
        }
      }
      html += "</section>";
      result.innerHTML = html;
    }
  }

  async function poll() {
    try {
      const res = await fetch("/api/recovery/status", {
        headers: { Accept: "application/json" },
        cache: "no-store",
      });
      if (res.ok) {
        const data = await res.json();
        if (data.run) {
          renderRun(data.run);
          if (data.run.status === "running") {
            setTimeout(poll, 1500);
            return;
          }
        }
      }
    } catch (err) {
      setTimeout(poll, 2500);
      return;
    }
    polling = false;
    if (btn) btn.disabled = false;
  }

  function startPolling() {
    if (btn) btn.disabled = true;
    if (!polling) {
      polling = true;
      setTimeout(poll, 800);
    }
  }

  if (form) {
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      if (hint) hint.textContent = "验证已提交，正在运行…";
      startPolling();
      fetch("/api/recovery/verify", { method: "POST", body: new FormData(form) })
        .then(async function (res) {
          const data = await res.json().catch(function () { return null; });
          if (!res.ok) {
            if (hint) hint.textContent = (data && data.error) || ("提交失败：" + res.status);
          }
        })
        .catch(function () {
          if (hint) hint.textContent = "提交请求失败，请重试。";
        });
    });
  }

  // Page loaded while a verification is already running (e.g. submitted via
  // the no-JS form in another tab, or service restarted mid-run).
  if (panel && panel.dataset.status === "running") startPolling();
})();
