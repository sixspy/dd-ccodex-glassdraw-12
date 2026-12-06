(function (global) {
  const { defineComponent, ref, onMounted, h } = Vue;

  const GaugesView = defineComponent({
    name: "GaugesView",
    setup() {
      const rows = ref([]);
      const summary = ref({});
      const form = ref({
        sample_tube_no: "",
        kiln_slot_code: "K-A01",
        measured_mm: 1.4,
        gauge_reading_ok: true,
      });
      const err = ref("");
      const okMsg = ref("");
      const fixing = ref(false);

      async function load() {
        try {
          const a = await GlassApi.gauges.list();
          rows.value = a.items || [];
          summary.value = await GlassApi.gauges.summary();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function submit() {
        err.value = "";
        okMsg.value = "";
        try {
          await GlassApi.gauges.create(form.value);
          form.value.sample_tube_no = "";
          await load();
        } catch (e) {
          err.value = e.message;
        }
      }

      async function markReturn(id) {
        await GlassApi.gauges.markReturn(id);
        await load();
      }

      async function remediateMisHang() {
        err.value = "";
        okMsg.value = "";
        fixing.value = true;
        try {
          const r = await GlassApi.samples.remediate("Q-12", { actor: "联检页修复" });
          const c = r.counts || {};
          okMsg.value =
            "Q-12 已原子挂回源窑 K2：K2=" + (c.K2 != null ? c.K2 : "?") +
            " 支 / K9=" + (c.K9 != null ? c.K9 : "?") +
            " 支；K9 错证已作废，K2 检定 " + (r.corrected_cert_no || "已对齐");
          await load();
        } catch (e) {
          err.value = e.message;
        } finally {
          fixing.value = false;
        }
      }

      onMounted(load);

      return function render() {
        const mismatchCount = Number(summary.value.cross_kiln_mismatches || 0);
        return h("div", {}, [
          h("h2", { class: "page-title" }, "测厚联检"),
          err.value ? h("div", { class: "alert error" }, err.value) : null,
          okMsg.value ? h("div", { class: "alert ok" }, okMsg.value) : null,
          h("div", { class: "grid-3" }, [
            tile("待回样", summary.value.pending_samples),
            tile("空读次数", summary.value.bad_reads),
            tile("均值壁厚", summary.value.avg_wall_mm || "—"),
          ]),
          h("div", { class: "card", style: "border-left:4px solid #b0413e" }, [
            h("h3", {}, "跨窑错挂处置（Q-12 → 源窑 K2）"),
            h("p", { style: "margin:0.35rem 0;color:#5a6b7b" },
              "样管 Q-12 的原窑位为 K2；若页面挂到邻窑 K9，K9 壁厚不得写成 K2 检定。" +
              "修复将在同一原子事务内隔离 K9 错挂行、作废 K9 错证、对齐 K2/K9 支数并升正 K2 检定。"),
            h("button", {
              class: mismatchCount > 0 ? "" : "secondary",
              disabled: fixing.value,
              onClick: remediateMisHang,
            }, fixing.value ? "修复中…" : "原子修复 Q-12 错挂并挂回 K2"),
          ]),
          h("div", { class: "card" }, [
            h("h3", {}, "新测录入"),
            h("label", {}, "样管号"),
            h("input", {
              value: form.value.sample_tube_no,
              onInput: function (e) {
                form.value.sample_tube_no = e.target.value;
              },
            }),
            h("label", {}, "窑位"),
            h("input", {
              value: form.value.kiln_slot_code,
              onInput: function (e) {
                form.value.kiln_slot_code = e.target.value;
              },
            }),
            h("label", {}, "壁厚 mm"),
            h("input", {
              type: "number",
              step: "0.01",
              value: form.value.measured_mm,
              onInput: function (e) {
                form.value.measured_mm = Number(e.target.value);
              },
            }),
            h("label", {}, "仪读状态"),
            h(
              "select",
              {
                value: form.value.gauge_reading_ok ? "1" : "0",
                onChange: function (e) {
                  form.value.gauge_reading_ok = e.target.value === "1";
                },
              },
              [h("option", { value: "1" }, "有效读数"), h("option", { value: "0" }, "空读")]
            ),
            h("button", { onClick: submit }, "登记联检"),
          ]),
          h("div", { class: "card" }, [
            h(
              "table",
              { class: "data" },
              h("thead", {}, [
                h("tr", {}, [
                  h("th", {}, "样管号"),
                  h("th", {}, "权威源窑"),
                  h("th", {}, "挂接窑位"),
                  h("th", {}, "壁厚"),
                  h("th", {}, "状态"),
                  h("th", {}, "操作"),
                ]),
              ]),
              h(
                "tbody",
                {},
                rows.value.map(function (r) {
                  const source = r.source_slot_code || r.kiln_slot_code;
                  const sourceBadge = r.quarantined
                    ? h("span", { class: "badge err" }, source + "（源窑）")
                    : r.source_mismatch
                      ? h("span", { class: "badge warn" }, source + "（源窑）")
                      : h("span", { class: "badge ok" }, source);
                  const hangCell = r.kiln_slot_code === source
                    ? r.kiln_slot_code
                    : h("span", {}, [
                        r.kiln_slot_code,
                        r.quarantined ? h("span", { class: "badge err", style: "margin-left:6px" }, "错挂隔离")
                                      : h("span", { class: "badge warn", style: "margin-left:6px" }, "邻窑错挂"),
                      ]);
                  return h("tr", { key: r.id }, [
                    h("td", {}, r.sample_tube_no),
                    h("td", {}, sourceBadge),
                    h("td", {}, hangCell),
                    h("td", {}, r.measured_mm != null ? r.measured_mm : "—"),
                    h("td", {}, r.status_label || "—"),
                    h(
                      "td",
                      {},
                      !r.sample_returned
                        ? h(
                            "button",
                            { class: "secondary", onClick: function () { markReturn(r.id); } },
                            "样已回"
                          )
                        : "已回"
                    ),
                  ]);
                })
              )
            ),
          ]),
        ]);
      };

      function tile(lbl, num) {
        return h("div", { class: "card stat-tile" }, [
          h("div", { class: "num" }, String(num)),
          h("div", { class: "lbl" }, lbl),
        ]);
      }
    },
  });

  global.GlassGaugesView = GaugesView;
})(window);