/**
 * Pixel Photo Sync — Google Photos 安全清理执行脚本（Fail-Closed 强校验版）
 * 严禁且不包含任何“永久清空回收站”接口；所有移入回收站的照片保留 60 天，支持随时一键还原。
 *
 * 硬性安全校验：
 *   1) 校验计划有效期（默认 <= 7 天，防陈旧计划误删已变更照片）
 *   2) 校验 trash_media_keys.length === trash_dedup_keys.length === summary.total_to_trash 且非空
 *   3) 严格解析每个 batchexecute RPC 返回载荷（识别 er/null/登录跳转立即抛错中止，绝不假成功）
 *   4) 执行后要求核对响应并提醒重跑 export_cloud_inventory.js 复验
 */
(async () => {
  const MODE = window.PIXEL_CLEANUP_MODE || "album"; // "album" | "trash" | "restore"
  if (!/^\/(u\/\d+\/?)?$/.test(window.location.pathname)) {
    throw new Error(`请切换到 Google Photos 主图库首页 (https://photos.google.com/ 或 /u/N/) 再运行，当前路径为 ${window.location.pathname}`);
  }
  const plan = window.PIXEL_CLEANUP_PLAN;
  if (!plan || !Array.isArray(plan.trash_dedup_keys) || !Array.isArray(plan.trash_media_keys) || !Array.isArray(plan.actions)) {
    throw new Error("请先在控制台执行 window.PIXEL_CLEANUP_PLAN = <cleanup_plan_*.json 内容>; 再运行本脚本。");
  }
  const g = window.WIZ_global_data;
  if (!g || !g.SNlM0e || !g.FdrFJe || !g.cfb2h) {
    throw new Error("请在已登录的 https://photos.google.com 页面运行。");
  }

  // 1) Strict plan & inventory freshness + 1:1 action parity checks (fail-closed on missing/NaN)
  const maxAgeDays = Number(plan.max_age_days);
  const genEpoch = Number(plan.generated_epoch);
  if (!Number.isFinite(maxAgeDays) || maxAgeDays <= 0 || maxAgeDays > 30 || !Number.isFinite(genEpoch) || genEpoch <= 0) {
    throw new Error(`清理计划缺少有效时间戳/有效期字段 (generated_epoch=${plan.generated_epoch}, max_age_days=${plan.max_age_days})，拒绝执行！`);
  }
  const nowSec = Date.now() / 1000;
  const ageDays = (nowSec - genEpoch) / 86400;
  if (ageDays < -0.5 || ageDays > maxAgeDays) {
    throw new Error(`清理计划已过期或时间异常 (${ageDays.toFixed(1)} 天，允许 <= ${maxAgeDays} 天)，请重新导出云端清单并生成最新计划！`);
  }
  if (!plan.inventory_exported_at) {
    throw new Error("清理计划缺少必填的 inventory_exported_at 字段，无法验证源清单新鲜度，拒绝执行！");
  }
  const invMs = Date.parse(plan.inventory_exported_at);
  if (!Number.isFinite(invMs)) {
    throw new Error(`inventory_exported_at 格式无效: ${plan.inventory_exported_at}`);
  }
  const invAgeDays = (Date.now() - invMs) / (86400 * 1000);
  if (invAgeDays < -0.5 || invAgeDays > maxAgeDays) {
    throw new Error(`源云端清单已过期或时间异常 (${invAgeDays.toFixed(1)} 天，允许 <= ${maxAgeDays} 天)，请先重新导出清单！`);
  }
  const expectedTotal = Number(plan.summary?.total_to_trash ?? -1);
  if (
    expectedTotal <= 0 ||
    plan.actions.length !== expectedTotal ||
    plan.trash_media_keys.length !== expectedTotal ||
    plan.trash_dedup_keys.length !== expectedTotal ||
    plan.trash_media_keys.some((k) => !k) ||
    plan.trash_dedup_keys.some((k) => !k)
  ) {
    throw new Error(
      `清理计划键集合校验失败：expected=${expectedTotal}, actions=${plan.actions.length}, mediaKeys=${plan.trash_media_keys.length}, dedupKeys=${plan.trash_dedup_keys.length}`
    );
  }
  for (let i = 0; i < expectedTotal; i += 1) {
    if (plan.actions[i]?.trash?.mediaKey !== plan.trash_media_keys[i] || plan.actions[i]?.trash?.dedupKey !== plan.trash_dedup_keys[i]) {
      throw new Error(`清理计划第 ${i} 项 actions 与键数组不一致，拒绝执行！`);
    }
  }

  const signedInEmail = String(g.oPEP7c || "").trim();
  const planEmail = String(plan.google_email || "").trim();
  if (!planEmail || !signedInEmail) {
    throw new Error(
      `账号邮箱校验缺失，拒绝执行！plan.google_email="${planEmail || "空"}", 当前浏览器登录="${signedInEmail || "空"}"。请使用最新导出脚本重新导出清单并生成计划。`
    );
  }
  if (signedInEmail.toLowerCase() !== planEmail.toLowerCase()) {
    throw new Error(
      `账号邮箱不匹配，拒绝执行！当前浏览器登录="${signedInEmail}"，但清理计划归属="${planEmail}" (account=${plan.account})。请切换到对应 Google 账号标签页再运行！`
    );
  }
  const userPrefixMatch = window.location.pathname.match(/^(\/u\/\d+)(?:\/|$)/);
  const apiBase = userPrefixMatch ? `${userPrefixMatch[1]}/_/PhotosUi/data/batchexecute` : `/_/PhotosUi/data/batchexecute`;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function rpc(rpcid, requestData, attempt = 1) {
    const wrapped = [[[rpcid, JSON.stringify(requestData), null, "generic"]]];
    const body = `f.req=${encodeURIComponent(JSON.stringify(wrapped))}&at=${encodeURIComponent(g.SNlM0e)}&`;
    const qs = new URLSearchParams({
      rpcids: rpcid,
      "source-path": window.location.pathname,
      "f.sid": g.FdrFJe,
      bl: g.cfb2h,
      pageId: "none",
      rt: "c",
    });
    const resp = await fetch(`${apiBase}?${qs}`, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded;charset=UTF-8" },
      body,
      credentials: "include",
    });
    if (!resp.ok) {
      if (attempt < 4 && (resp.status === 429 || resp.status >= 500)) {
        await sleep(3000 * attempt);
        return rpc(rpcid, requestData, attempt + 1);
      }
      throw new Error(`RPC ${rpcid} HTTP ${resp.status}`);
    }
    const text = await resp.text();
    if (!text.includes("wrb.fr") && !text.includes("er")) {
      throw new Error(`RPC ${rpcid} 返回非 batchexecute 响应（可能登录态过期），已中止。`);
    }
    for (const line of text.split("\n")) {
      if (!line.startsWith("[")) continue;
      let arr;
      try {
        arr = JSON.parse(line);
      } catch (_) {
        continue;
      }
      for (const chunk of arr) {
        if (!Array.isArray(chunk)) continue;
        if (chunk[0] === "er" && chunk[1] === rpcid) {
          throw new Error(`RPC ${rpcid} 服务端拒绝: code=${chunk[5]} raw=${JSON.stringify(chunk).slice(0, 200)}`);
        }
        if (chunk[0] === "wrb.fr" && chunk[1] === rpcid) {
          if (typeof chunk[2] !== "string") {
            throw new Error(`RPC ${rpcid} 返回空载荷，疑似操作未生效，已中止！`);
          }
          return JSON.parse(chunk[2]);
        }
      }
    }
    throw new Error(`RPC ${rpcid} 未收到 wrb.fr 确认响应，操作状态未知，已中止！`);
  }

  if (MODE === "album") {
    if (!confirm(`当前 Google 账号：${signedInEmail}\n计划目标账号：${plan.account}\n确认将 ${expectedTotal} 项加入待审复核相册？（不会删除任何照片）`)) {
      console.log("[pixel-sync] 已取消。");
      return;
    }
    const albumName = `PixelSync-待删复核-${plan.account || "acc"}-${new Date().toISOString().slice(0, 10)}`;
    const created = await rpc("OXvT9d", [albumName, null, 2]);
    const albumKey = created?.[0]?.[0];
    if (typeof albumKey !== "string" || !albumKey) {
      throw new Error(`创建待审相册失败，响应异常: ${JSON.stringify(created).slice(0, 200)}`);
    }
    const keys = plan.trash_media_keys;
    for (let i = 0; i < keys.length; i += 200) {
      const batch = keys.slice(i, i + 200);
      const res = await rpc("E1Cajb", [batch, albumKey]);
      if (!Array.isArray(res) || res.length === 0) {
        throw new Error(`E1Cajb 批次 ${i}-${i + batch.length} 响应为空或结构异常 (${JSON.stringify(res).slice(0, 200)})，已中止！`);
      }
      console.log(`[pixel-sync] 已加入待审相册 "${albumName}": ${Math.min(i + 200, keys.length)} / ${keys.length}`);
      await sleep(1000);
    }
    console.log(`[pixel-sync] ✅ 全部 ${keys.length} 项已加入待审相册 "${albumName}"（未删除任何照片）。复核无误后设 window.PIXEL_CLEANUP_MODE="trash" 重新运行。`);
    return;
  }

  if (MODE === "trash" || MODE === "restore") {
    const keys = plan.trash_dedup_keys;
    const actionLabel = MODE === "trash" ? "移入 60 天回收站" : "从回收站还原";
    if (!confirm(`⚠️ 账号与相册核对！\n当前浏览器登录：${signedInEmail}\n计划目标账号：${plan.account}\n注意：导出接口不含相册归属，请确保已通过 MODE="album" 人工核对过待删相册。\n确认对 ${keys.length} 项执行【${actionLabel}】？`)) {
      console.log("[pixel-sync] 已取消。");
      return;
    }
    for (let i = 0; i < keys.length; i += 100) {
      const batch = keys.slice(i, i + 100);
      const req = MODE === "trash" ? [null, 1, batch, 3] : [null, 3, batch, 2];
      const res = await rpc("XwAOJf", req);
      if (!Array.isArray(res) || res.length === 0) {
        throw new Error(`XwAOJf (${actionLabel}) 批次 ${i}-${i + batch.length} 响应为空或结构异常 (${JSON.stringify(res).slice(0, 200)})，已中止！`);
      }
      console.log(`[pixel-sync] ${actionLabel}已获服务端确认：${Math.min(i + 100, keys.length)} / ${keys.length}`);
      await sleep(1500);
    }
    console.log(`[pixel-sync] ✅ 已提交全部 ${keys.length} 项【${actionLabel}】RPC 批次回执。请注意：必须刷新页面并重跑 export_cloud_inventory.js 核对回收站数量后才算最终生效！`);
    return;
  }

  throw new Error(`不支持的 MODE=${MODE}，可选值: "album" | "trash" | "restore"`);
})();
