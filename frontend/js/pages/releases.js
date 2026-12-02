/* 冷链跨段 · 放行证（f02：未绑仪禁正式放行 / 旁路拒痕双轨 / 影子对账） */
(function () {
  const F02_BOX = "甬苗匣12";

  /* 中转旁路账册：拒签痕迹列表 + 拒因详情（单轨，不与证册叠印） */
  async function refreshDenied() {
    const host = document.getElementById("denied-table");
    if (!host) return;
    try {
      const data = await CS.api("GET", "/api/releases/denied");
      const items = data.items || [];
      if (!items.length) {
        host.innerHTML =
          '<p class="empty">暂无拒签留痕。对未绑记录仪的箱点「正式签发」，' +
          "拒因会收进本中转旁路账册。</p>";
        return;
      }
      const keys = ["id", "trace_no", "box_code", "reject_reason", "outcome", "actor", "requested_at"];
      let html =
        "<table><thead><tr>" +
        keys.map((k) => `<th>${CS.esc(CS.label(k) === k && k === "trace_no" ? "痕号" : CS.label(k))}</th>`).join("") +
        "<th>拒因详情</th></tr></thead><tbody>";
      for (const t of items) {
        html += "<tr>" +
          keys
            .map((k) => {
            const v = t[k] ?? "";
            if (k === "outcome") return `<td>${CS.statusBadge(v)}</td>`;
            if (k === "reject_reason") return `<td class="reason-cell">${CS.esc(v)}</td>`;
            return `<td>${CS.esc(v)}</td>`;
          })
            .join("") +
          `<td class="row-actions"><button type="button" class="btn-sm" data-denied-detail="${t.id}">打开拒因详情</button></td>` +
          "</tr>";
      }
      html += "</tbody></table>";
      host.innerHTML = html;
      host.querySelectorAll("[data-denied-detail]").forEach((btn) => {
        btn.addEventListener("click", async () => {
          const id = btn.getAttribute("data-denied-detail");
          try {
            const d = await CS.api("GET", `/api/releases/denied/${id}`);
            CS.openModal(`拒因详情 · ${d.item.trace_no}（箱号 ${d.item.box_code}）`, CS.detailTable(d.item));
          } catch (e) {
            CS.flash(String(e.message || e), true);
          }
        });
      });
    } catch (e) {
      host.innerHTML = `<p class="empty">拒痕读取失败：${CS.esc(String(e.message || e))}</p>`;
    }
  }

  /* 同事务双写联查 · 影子对账 */
  async function runReconcile(box) {
    const out = document.getElementById("reconcile-out");
    if (!out) return;
    const target = (box || document.getElementById("reconcile-box")?.value || F02_BOX).trim();
    if (!target) {
      out.textContent = "请输入箱号";
      return;
    }
    try {
      const r = await CS.api(
        "GET",
        "/api/releases/reconcile?box_code=" + encodeURIComponent(target)
      );
      let text = `影子对账箱号：${r.box_code}\n`;
      text += `敲定证册读集合（被选轨）：${r.selected_track}\n`;
      text += `正式证 ${r.formal_certs.length} 张：` +
        (r.formal_certs.length
          ? r.formal_certs.map((c) => `${c.cert_no}[${c.status}]`).join("、")
          : "无（正式证不新增）") + "\n";
      text += `绑箱记录 ${r.bindings.length} 条，其中有效 ` +
        `${r.bindings.filter((b) => b.status === "有效").length} 条；` +
        `冷链快照键 ${r.snapshot_keys.length} 枚\n`;
      text += `中转旁路拒痕 ${r.bypass_traces.length} 条\n`;
      text += `对账结论：${r.consistent ? "两轨一致" : "存在差异"}\n`;
      if (r.mismatches.length) {
        text += "差异：\n" + r.mismatches.map((m) => ` - ${m}`).join("\n") + "\n";
      }
      out.textContent = text;
    } catch (e) {
      out.textContent = String(e.message || e);
    }
  }

  /* 柜台四下的第一下：一键挂出甬苗匣12 正式签发夹具（仍需人工点提交） */
  function fillF02Fixture() {
    const form = document.getElementById("action-form");
    if (!form) return;
    const stamp = new Date().toISOString().replace(/[-:T.Z]/g, "").slice(0, 14);
    const set = (name, value) => {
      const el = form.elements.namedItem(name);
      if (el) el.value = value;
    };
    set("cert_no", `RC-F02-WEB-${stamp}`);
    set("box_code", F02_BOX);
    set("cert_kind", "正式");
    set("status", "正式");
    set("void_reason", "");
    CS.flash("已填入甬苗匣12正式签发：请先到记录仪绑箱页核对空绑，再点提交");
  }

  CS.bindPage({
    active: "releases",
    apiBase: "/api/releases",
    preferredKeys: ["id", "cert_no", "box_code", "cert_kind", "status", "issued_at"],
    detail: true,
    afterSubmit: async () => {
      await refreshDenied();
      const boxEl = document.getElementById("reconcile-box");
      if (boxEl && boxEl.value.trim() === F02_BOX) await runReconcile(F02_BOX);
    },
  });

  document.getElementById("btn-denied-refresh")?.addEventListener("click", () => refreshDenied());
  document.getElementById("btn-reconcile")?.addEventListener("click", () => runReconcile());
  document.getElementById("btn-fill-f02")?.addEventListener("click", fillF02Fixture);

  // 首屏即把甬苗匣12 的旁路拒痕与对账摆出来，供柜台核对。
  refreshDenied();
  const reconcileBox = document.getElementById("reconcile-box");
  if (reconcileBox && !reconcileBox.value) reconcileBox.value = F02_BOX;
  runReconcile(F02_BOX);
})();
