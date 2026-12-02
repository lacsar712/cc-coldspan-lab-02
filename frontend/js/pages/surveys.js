/* 冷链跨段 · 交班贯验（f02：齐套灯未绑仪即熄灭） */
(function () {
  CS.bindPage({
    active: 'surveys',
    apiBase: '/api/surveys',
    preferredKeys: ['id', 'survey_no', 'box_code', 'kit_light', 'status', 'concluded_at'],
    formMap: {

    },
  });

  async function refreshKitLight() {
    const out = document.getElementById('kit-light-out');
    const boxEl = document.getElementById('kit-box');
    if (!out) return;
    const box = (boxEl && boxEl.value || '').trim();
    if (!box) {
      out.textContent = '请输入箱号';
      return;
    }
    try {
      const s = await CS.api('GET', '/api/surveys/kit-light?box_code=' + encodeURIComponent(box));
      out.textContent =
        `箱号：${s.box_code}\n` +
        `存量灯值：${s.declared_kit_light || '无贯验单'}\n` +
        `有效绑仪：${s.binding_ok ? '是' : '否（记录仪绑箱对空绑）'}\n` +
        `齐套灯实读：${s.kit_light}\n` +
        `说明：${s.note}`;
    } catch (e) {
      out.textContent = String(e.message || e);
    }
  }

  document.getElementById('btn-kit-light')?.addEventListener('click', refreshKitLight);
  refreshKitLight();
})();
