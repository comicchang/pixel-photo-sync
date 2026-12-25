// ==UserScript==
// @name         Pixel Photo Sync — Google Photos 导出与安全清理助手
// @namespace    https://github.com/comicchang/pixel-photo-sync
// @version      1.0.0
// @description  100% 同源只读导出 Google Photos 全库清单（支持 /u/N 多账号），并支持载入 cleanup_plan_*.json 分批执行「待删复核相册 → 60天回收站 → 一键还原」（严禁且不含永久清空接口）。
// @author       pixel-photo-sync
// @match        https://photos.google.com/*
// @grant        none
// @run-at       document-idle
// ==/UserScript==

(function () {
  "use strict";

  if (window.__PIXEL_PHOTO_SYNC_USERSCRIPT_LOADED__) return;
  window.__PIXEL_PHOTO_SYNC_USERSCRIPT_LOADED__ = true;

  const ACC_MAP_STORAGE_KEY = "pixel_sync_email_to_account_v1";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function getWiz() {
    const g = window.WIZ_global_data;
    if (!g || !g.SNlM0e || !g.FdrFJe || !g.cfb2h) return null;
    return g;
  }

  function getSignedInEmail() {
    const g = getWiz();
    const email = g ? String(g.oPEP7c || "").trim() : "";
    return email.includes("@") ? email : "";
  }

  function getUserPrefix() {
    const m = window.location.pathname.match(/^(\/u\/\d+)(?:\/|$)/);
    return m ? m[1] : "";
  }

  function isMainLibraryRoot() {
    return /^\/(u\/\d+\/?)?$/.test(window.location.pathname);
  }

  function getApiBase() {
    const prefix = getUserPrefix();
    return prefix ? `${prefix}/_/PhotosUi/data/batchexecute` : `/_/PhotosUi/data/batchexecute`;
  }

  function loadAccountMap() {
    try {
      const raw = window.localStorage.getItem(ACC_MAP_STORAGE_KEY);
      const parsed = raw ? JSON.parse(raw) : {};
      return parsed && typeof parsed === "object" ? parsed : {};
    } catch (_) {
      return {};
    }
  }

  function saveAccountMapping(email, account) {
    if (!email || !account) return;
    try {
      const map = loadAccountMap();
      map[email.toLowerCase()] = account;
      window.localStorage.setItem(ACC_MAP_STORAGE_KEY, JSON.stringify(map));
    } catch (_) {
      // ignore storage quota / private mode
    }
  }

  async function rpc(rpcid, requestData, attempt = 1, retryBaseMs = 2000) {
    const g = getWiz();
    if (!g) {
      throw new Error("未检测到 Google Photos 登录态 (WIZ_global_data)，请刷新页面后重试。");
    }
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
    const resp = await fetch(`${getApiBase()}?${qs}`, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded;charset=UTF-8" },
      body,
      credentials: "include",
    });
    if (!resp.ok) {
      if (attempt < 4 && (resp.status === 429 || resp.status >= 500)) {
        await sleep(retryBaseMs * attempt);
        return rpc(rpcid, requestData, attempt + 1, retryBaseMs);
      }
      throw new Error(`RPC ${rpcid} HTTP ${resp.status}`);
    }
    const text = await resp.text();
    if (!text.includes("wrb.fr") && !text.includes("er")) {
      throw new Error(`RPC ${rpcid} 返回非 batchexecute 响应（可能登录态已过期，请刷新页面重登）。`);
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
            throw new Error(`RPC ${rpcid} 响应载荷为空/异常: ${JSON.stringify(chunk).slice(0, 200)}`);
          }
          return JSON.parse(chunk[2]);
        }
      }
    }
    throw new Error(`RPC ${rpcid} 未解析到有效 wrb.fr 载荷，拒绝静默截断。`);
  }

  function validateCleanupPlan(plan, signedInEmail) {
    if (!plan || typeof plan !== "object") {
      throw new Error("JSON 内容不是有效对象。");
    }
    if (!Array.isArray(plan.trash_dedup_keys) || !Array.isArray(plan.trash_media_keys) || !Array.isArray(plan.actions)) {
      throw new Error("缺少 trash_dedup_keys / trash_media_keys / actions 数组。");
    }
    const maxAgeDays = Number(plan.max_age_days);
    const genEpoch = Number(plan.generated_epoch);
    if (!Number.isFinite(maxAgeDays) || maxAgeDays <= 0 || maxAgeDays > 30 || !Number.isFinite(genEpoch) || genEpoch <= 0) {
      throw new Error(`清理计划缺少有效时间戳/有效期字段 (generated_epoch=${plan.generated_epoch}, max_age_days=${plan.max_age_days})。`);
    }
    const ageDays = (Date.now() / 1000 - genEpoch) / 86400;
    if (ageDays < -0.5 || ageDays > maxAgeDays) {
      throw new Error(`清理计划已过期或时间异常 (${ageDays.toFixed(1)} 天，允许 <= ${maxAgeDays} 天)，请重新导出清单生成计划！`);
    }
    if (!plan.inventory_exported_at) {
      throw new Error("清理计划缺少必填的 inventory_exported_at 字段。");
    }
    const invMs = Date.parse(plan.inventory_exported_at);
    if (!Number.isFinite(invMs)) {
      throw new Error(`inventory_exported_at 格式无效: ${plan.inventory_exported_at}`);
    }
    const invAgeDays = (Date.now() - invMs) / (86400 * 1000);
    if (invAgeDays < -0.5 || invAgeDays > maxAgeDays) {
      throw new Error(`源云端清单已过期 (${invAgeDays.toFixed(1)} 天，允许 <= ${maxAgeDays} 天)，请先重新导出清单！`);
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
        `键集合校验失败：expected=${expectedTotal}, actions=${plan.actions.length}, mediaKeys=${plan.trash_media_keys.length}, dedupKeys=${plan.trash_dedup_keys.length}`
      );
    }
    for (let i = 0; i < expectedTotal; i += 1) {
      if (plan.actions[i]?.trash?.mediaKey !== plan.trash_media_keys[i] || plan.actions[i]?.trash?.dedupKey !== plan.trash_dedup_keys[i]) {
        throw new Error(`第 ${i} 项 actions 与键数组不一致，拒绝执行！`);
      }
    }
    const planEmail = String(plan.google_email || "").trim();
    if (!planEmail || !signedInEmail) {
      throw new Error(`账号邮箱校验缺失：plan.google_email="${planEmail || "空"}", 当前登录="${signedInEmail || "空"}"。`);
    }
    if (signedInEmail.toLowerCase() !== planEmail.toLowerCase()) {
      throw new Error(
        `账号邮箱不匹配！当前浏览器登录 "${signedInEmail}"，但清理计划归属 "${planEmail}" (account=${plan.account})。请切到对应账号标签页！`
      );
    }
    return {
      account: String(plan.account || ""),
      googleEmail: planEmail,
      total: expectedTotal,
      byReason: plan.summary?.by_reason || {},
      reclaimGb: ((Number(plan.summary?.reclaim_quota_bytes) || 0) / (1024 ** 3)).toFixed(2),
      trashGb: ((Number(plan.summary?.total_trash_bytes) || 0) / (1024 ** 3)).toFixed(2),
    };
  }

  async function runExport(accountLabel, onProgress, shouldAbort) {
    if (!isMainLibraryRoot()) {
      throw new Error(`请先切换到 Google Photos 主图库首页 (${getUserPrefix() || ""}/) 再导出，当前路径为 ${window.location.pathname}`);
    }
    const signedInEmail = getSignedInEmail();
    if (!signedInEmail) {
      throw new Error("无法读取当前登录 Google 邮箱 (WIZ_global_data.oPEP7c)，请刷新主图库页后重试。");
    }
    const cleanAccount = String(accountLabel || "").trim();
    if (!/^[A-Za-z0-9_-]+$/.test(cleanAccount)) {
      throw new Error("请填写有效的本地账号名（如 alice 或 bob，仅允许字母/数字/_/-）。");
    }
    saveAccountMapping(signedInEmail, cleanAccount);

    const itemsByKey = new Map();
    const seenPageIds = new Set();
    let pageId = null;
    let pageNum = 0;

    onProgress(5, `开始只读扫描图库 (${cleanAccount} / ${signedInEmail})...`);
    while (true) {
      if (shouldAbort()) throw new Error("已手动取消导出。");
      pageNum += 1;
      const data = await rpc("lcxiM", [pageId, null, 500, null, 1, 3], 1, 2000);
      if (!Array.isArray(data)) {
        throw new Error(`lcxiM 第 ${pageNum} 页返回结构异常，中止导出。`);
      }
      const list = Array.isArray(data[0]) ? data[0] : [];
      for (const raw of list) {
        const mediaKey = raw?.[0];
        if (!mediaKey || itemsByKey.has(mediaKey)) continue;
        const tail = raw?.at?.(-1);
        const isOwned =
          Array.isArray(raw?.[7]) && raw[7].length > 0
            ? raw[7].filter((sub) => Array.isArray(sub) && sub.includes(27)).length === 0
            : false;
        const liveMeta = tail?.[146008172];
        const isLivePhoto = Array.isArray(liveMeta)
          ? liveMeta.some((v) => v != null && v !== 0 && v !== false)
          : Boolean(liveMeta);
        itemsByKey.set(mediaKey, {
          mediaKey,
          timestamp: raw?.[2] ?? null,
          timezoneOffset: raw?.[4] ?? null,
          creationTimestamp: raw?.[5] ?? null,
          dedupKey: raw?.[3] ?? null,
          resWidth: raw?.[1]?.[1] ?? null,
          resHeight: raw?.[1]?.[2] ?? null,
          isArchived: Boolean(raw?.[13]),
          isFavorite: Boolean(tail?.[163238866]?.[0]),
          duration: tail?.[76647426]?.[0] ?? null,
          isLivePhoto,
          livePhotoDuration: liveMeta?.[1] ?? null,
          isOwned,
        });
      }
      onProgress(Math.min(45, 5 + pageNum), `索引扫描第 ${pageNum} 页完成，已收集 ${itemsByKey.size} 条...`);
      const nextPage = data[1] || null;
      if (list.length === 0 && nextPage) {
        throw new Error(`lcxiM 第 ${pageNum} 页返回空列表但仍有 nextPage (${nextPage})，拒绝静默截断。`);
      }
      if (!nextPage) break;
      if (seenPageIds.has(nextPage)) {
        throw new Error(`lcxiM 检测到重复 pageId (${nextPage})，中止防止死循环。`);
      }
      seenPageIds.add(nextPage);
      pageId = nextPage;
      await sleep(250);
    }

    const allKeys = Array.from(itemsByKey.keys());
    const BATCH = 2000;
    const emptyFlags = [
      null, null, null, null, null, null, null, null, null, null, null, null,
      null, null, null, null, null, null, null, null, null, null, null, null,
      [], null, null, null, null, null, null, null, null, null, null, [],
    ];
    let enrichedCount = 0;
    for (let i = 0; i < allKeys.length; i += BATCH) {
      if (shouldAbort()) throw new Error("已手动取消导出。");
      const chunk = allKeys.slice(i, i + BATCH);
      const req = [[[chunk.map((k) => [k])], [emptyFlags]]];
      const resp = await rpc("EWgK9e", req, 1, 2000);
      const details = resp?.[0]?.[1];
      if (!Array.isArray(details)) {
        throw new Error(`EWgK9e 批次 ${i}-${i + chunk.length} 返回结构异常，拒绝产出残缺清单。`);
      }
      for (const d of details) {
        const mk = d?.[0];
        const target = itemsByKey.get(mk);
        if (!target) continue;
        const meta = d?.[1];
        if (!Array.isArray(meta)) continue;
        const quotaTail = meta?.at?.(-1);
        const fileName = typeof meta?.[3] === "string" && meta[3].trim() ? meta[3].trim() : null;
        const sizeVal =
          typeof meta?.[9] === "number" && Number.isFinite(meta[9]) && meta[9] >= 0 && meta[9] < 1e12
            ? meta[9]
            : null;
        target.fileName = fileName;
        target.size = sizeVal;
        target.takesUpSpace = quotaTail?.[0] == null ? null : quotaTail[0] === 1;
        target.spaceTaken = quotaTail?.[1] ?? null;
        target.isOriginalQuality = quotaTail?.[2] === 2 ? true : quotaTail?.[2] === 1 ? false : null;
        if (fileName !== null && sizeVal !== null) {
          enrichedCount += 1;
        }
      }
      const done = Math.min(i + BATCH, allKeys.length);
      const pct = 50 + Math.round((done / Math.max(1, allKeys.length)) * 48);
      onProgress(pct, `详情补齐：${done} / ${allKeys.length}（已补齐 ${enrichedCount}）`);
      await sleep(400);
    }

    if (allKeys.length > 0 && enrichedCount < allKeys.length * 0.95) {
      throw new Error(`详情补齐严重缺失 (${enrichedCount}/${allKeys.length})，拒绝导出残缺文件。`);
    }

    const payload = {
      account: cleanAccount,
      google_email: signedInEmail,
      source_path: window.location.pathname,
      exported_at: new Date().toISOString(),
      total: itemsByKey.size,
      enriched: enrichedCount,
      items: Array.from(itemsByKey.values()),
    };
    const filename = `cloud_inventory_${cleanAccount}_${new Date().toISOString().slice(0, 10)}.json`;
    const blob = new Blob([JSON.stringify(payload)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    onProgress(100, `✅ 导出完成：${filename}（${payload.total} 条，补齐 ${enrichedCount} 条）`);
  }

  async function runCleanup(plan, mode, onProgress, shouldAbort) {
    if (!isMainLibraryRoot()) {
      throw new Error(`请先切换到 Google Photos 主图库首页 (${getUserPrefix() || ""}/) 再执行清理。`);
    }
    const signedInEmail = getSignedInEmail();
    const info = validateCleanupPlan(plan, signedInEmail);

    if (mode === "album") {
      if (
        !window.confirm(
          `当前 Google 账号：${signedInEmail}\n计划目标账号：${info.account}\n确认将 ${info.total} 项加入待审复核相册？（0 删除风险，不会删除任何照片）`
        )
      ) {
        onProgress(0, "已取消创建待审相册。");
        return;
      }
      const albumName = `PixelSync-待删复核-${info.account || "acc"}-${new Date().toISOString().slice(0, 10)}`;
      onProgress(5, `正在创建待审相册 "${albumName}"...`);
      const created = await rpc("OXvT9d", [albumName, null, 2], 1, 3000);
      const albumKey = created?.[0]?.[0];
      if (typeof albumKey !== "string" || !albumKey) {
        throw new Error(`创建待审相册失败: ${JSON.stringify(created).slice(0, 200)}`);
      }
      const keys = plan.trash_media_keys;
      for (let i = 0; i < keys.length; i += 200) {
        if (shouldAbort()) throw new Error("已手动中止加入相册。");
        const batch = keys.slice(i, i + 200);
        const res = await rpc("E1Cajb", [batch, albumKey], 1, 3000);
        if (!Array.isArray(res) || res.length === 0) {
          throw new Error(`E1Cajb 批次 ${i}-${i + batch.length} 响应异常，已中止！`);
        }
        const done = Math.min(i + 200, keys.length);
        onProgress(10 + Math.round((done / keys.length) * 90), `已加入待审相册 "${albumName}"：${done} / ${keys.length}`);
        await sleep(1000);
      }
      onProgress(100, `✅ 全部 ${keys.length} 项已加入待审相册 "${albumName}"（未删除照片）。复核无误后可点击「移入 60 天回收站」。`);
      return;
    }

    if (mode === "trash" || mode === "restore") {
      const keys = plan.trash_dedup_keys;
      const actionLabel = mode === "trash" ? "移入 60 天回收站" : "从回收站一键还原";
      if (
        !window.confirm(
          `⚠️ 账号与相册复核确认！\n当前浏览器登录：${signedInEmail}\n计划目标账号：${info.account}\n共 ${keys.length} 项将执行【${actionLabel}】。\n${mode === "trash" ? "请确保已通过「待删复核相册」人工抽查无误（移入回收站后 60 天内可随时一键还原）。" : ""}\n是否继续？`
        )
      ) {
        onProgress(0, `已取消【${actionLabel}】。`);
        return;
      }
      for (let i = 0; i < keys.length; i += 100) {
        if (shouldAbort()) throw new Error(`已手动中止【${actionLabel}】（已完成前 ${i} 项）。`);
        const batch = keys.slice(i, i + 100);
        const req = mode === "trash" ? [null, 1, batch, 3] : [null, 3, batch, 2];
        const res = await rpc("XwAOJf", req, 1, 3000);
        if (!Array.isArray(res) || res.length === 0) {
          throw new Error(`XwAOJf (${actionLabel}) 批次 ${i}-${i + batch.length} 响应异常，已中止！`);
        }
        const done = Math.min(i + 100, keys.length);
        onProgress(Math.round((done / keys.length) * 100), `${actionLabel}已确认：${done} / ${keys.length}`);
        await sleep(1500);
      }
      onProgress(100, `✅ 全部 ${keys.length} 项【${actionLabel}】已完成！请刷新页面确认回收站状态。`);
      return;
    }

    throw new Error(`未知模式: ${mode}`);
  }

  // ===== Floating UI (DOM-only, zero innerHTML) =====
  function buildUI() {
    if (document.getElementById("pixel-sync-root")) return;

    const root = document.createElement("div");
    root.id = "pixel-sync-root";
    Object.assign(root.style, {
      position: "fixed",
      right: "18px",
      bottom: "18px",
      zIndex: "2147483640",
      fontFamily: "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
      fontSize: "13px",
      color: "#e8eaed",
    });

    const toggleBtn = document.createElement("button");
    toggleBtn.type = "button";
    toggleBtn.textContent = "📷 Pixel Sync";
    Object.assign(toggleBtn.style, {
      background: "#1a73e8",
      color: "#fff",
      border: "none",
      borderRadius: "999px",
      padding: "9px 15px",
      fontWeight: "600",
      fontSize: "13px",
      cursor: "pointer",
      boxShadow: "0 4px 14px rgba(0,0,0,0.35)",
    });

    const panel = document.createElement("div");
    Object.assign(panel.style, {
      display: "none",
      width: "360px",
      maxHeight: "82vh",
      overflowY: "auto",
      background: "#202124",
      border: "1px solid #3c4043",
      borderRadius: "12px",
      padding: "14px",
      boxShadow: "0 10px 32px rgba(0,0,0,0.5)",
    });

    const header = document.createElement("div");
    Object.assign(header.style, {
      display: "flex",
      justifyContent: "space-between",
      alignItems: "center",
      marginBottom: "10px",
    });
    const title = document.createElement("div");
    title.textContent = "Pixel Photo Sync 助手";
    title.style.fontWeight = "700";
    title.style.fontSize = "14px";
    const closeBtn = document.createElement("button");
    closeBtn.type = "button";
    closeBtn.textContent = "✕";
    Object.assign(closeBtn.style, {
      background: "transparent",
      border: "none",
      color: "#9aa0a6",
      fontSize: "15px",
      cursor: "pointer",
    });
    header.append(title, closeBtn);

    const statusLine = document.createElement("div");
    Object.assign(statusLine.style, {
      background: "#2d2e31",
      borderRadius: "8px",
      padding: "8px 10px",
      marginBottom: "10px",
      lineHeight: "1.45",
      fontSize: "12px",
      wordBreak: "break-all",
    });

    const jumpBtn = document.createElement("button");
    jumpBtn.type = "button";
    jumpBtn.textContent = "跳转到主图库首页";
    Object.assign(jumpBtn.style, {
      display: "none",
      width: "100%",
      marginBottom: "10px",
      padding: "7px",
      borderRadius: "6px",
      border: "1px solid #fbbc04",
      background: "#3b3214",
      color: "#fde293",
      cursor: "pointer",
      fontWeight: "600",
    });
    jumpBtn.addEventListener("click", () => {
      const target = `${getUserPrefix() || ""}/`;
      window.location.href = target;
    });

    function mkSection(labelText) {
      const box = document.createElement("div");
      Object.assign(box.style, {
        borderTop: "1px solid #3c4043",
        paddingTop: "10px",
        marginTop: "10px",
      });
      const lbl = document.createElement("div");
      lbl.textContent = labelText;
      Object.assign(lbl.style, { fontWeight: "600", marginBottom: "8px", color: "#8ab4f8" });
      box.appendChild(lbl);
      return box;
    }

    function mkBtn(text, bg) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = text;
      Object.assign(b.style, {
        width: "100%",
        padding: "8px 10px",
        borderRadius: "7px",
        border: "none",
        background: bg,
        color: "#fff",
        fontWeight: "600",
        cursor: "pointer",
        marginBottom: "6px",
        fontSize: "12.5px",
      });
      return b;
    }

    // Section 1: Export
    const secExport = mkSection("① 只读导出云端清单 (100% 只读)");
    const accRow = document.createElement("div");
    Object.assign(accRow.style, { display: "flex", gap: "6px", marginBottom: "8px", alignItems: "center" });
    const accInput = document.createElement("input");
    accInput.type = "text";
    accInput.placeholder = "本地账号名 (如 alice 或 bob)";
    Object.assign(accInput.style, {
      flex: "1",
      padding: "7px 8px",
      borderRadius: "6px",
      border: "1px solid #5f6368",
      background: "#303134",
      color: "#e8eaed",
      fontSize: "12.5px",
    });
    accRow.appendChild(accInput);
    const exportBtn = mkBtn("导出云端清单 (.json)", "#1a73e8");
    secExport.append(accRow, exportBtn);

    // Section 2: Cleanup
    const secClean = mkSection("② 安全分批清理 (免粘贴 JSON)");
    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.accept = ".json,application/json";
    Object.assign(fileInput.style, {
      width: "100%",
      marginBottom: "8px",
      color: "#bdc1c6",
      fontSize: "12px",
    });
    const planSummary = document.createElement("div");
    Object.assign(planSummary.style, {
      background: "#2d2e31",
      borderRadius: "6px",
      padding: "7px 9px",
      marginBottom: "8px",
      fontSize: "12px",
      color: "#bdc1c6",
      lineHeight: "1.45",
      whiteSpace: "pre-wrap",
    });
    planSummary.textContent = "请选择 cleanup_plan_<账号>_*.json 文件。";

    const albumBtn = mkBtn("① 生成待删复核相册 (0 删除风险)", "#188038");
    const trashBtn = mkBtn("② 移入 60 天回收站 (可还原)", "#d93025");
    const restoreBtn = mkBtn("③ 从回收站一键还原", "#5f6368");
    for (const b of [albumBtn, trashBtn, restoreBtn]) {
      b.disabled = true;
      b.style.opacity = "0.45";
      b.style.cursor = "not-allowed";
    }
    secClean.append(fileInput, planSummary, albumBtn, trashBtn, restoreBtn);

    // Progress + Log + Abort
    const progWrap = document.createElement("div");
    Object.assign(progWrap.style, { marginTop: "8px", borderTop: "1px solid #3c4043", paddingTop: "8px" });
    const barBg = document.createElement("div");
    Object.assign(barBg.style, {
      height: "6px",
      borderRadius: "999px",
      background: "#3c4043",
      overflow: "hidden",
      marginBottom: "6px",
    });
    const barFill = document.createElement("div");
    Object.assign(barFill.style, {
      width: "0%",
      height: "100%",
      background: "#8ab4f8",
      transition: "width 0.2s ease",
    });
    barBg.appendChild(barFill);

    const abortBtn = mkBtn("停止当前任务", "#ea8600");
    abortBtn.style.display = "none";

    const logBox = document.createElement("div");
    Object.assign(logBox.style, {
      background: "#171717",
      borderRadius: "6px",
      padding: "7px 8px",
      fontSize: "11.5px",
      lineHeight: "1.45",
      maxHeight: "120px",
      overflowY: "auto",
      color: "#bdc1c6",
      whiteSpace: "pre-wrap",
      wordBreak: "break-word",
    });
    logBox.textContent = "就绪。";
    progWrap.append(barBg, abortBtn, logBox);

    panel.append(header, statusLine, jumpBtn, secExport, secClean, progWrap);
    root.append(toggleBtn, panel);
    document.body.appendChild(root);

    let busy = false;
    let abortFlag = false;
    let loadedPlan = null;

    function setLog(msg, isErr = false) {
      logBox.style.color = isErr ? "#f28b82" : "#bdc1c6";
      logBox.textContent = msg;
      console[isErr ? "error" : "log"]("[pixel-sync]", msg);
    }

    function setProgress(pct, msg) {
      barFill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
      setLog(msg, false);
    }

    function setCleanupButtonsEnabled(enabled) {
      for (const b of [albumBtn, trashBtn, restoreBtn]) {
        b.disabled = !enabled || busy;
        b.style.opacity = !enabled || busy ? "0.45" : "1";
        b.style.cursor = !enabled || busy ? "not-allowed" : "pointer";
      }
    }

    function refreshContext() {
      const email = getSignedInEmail();
      const prefix = getUserPrefix() || "/";
      const onRoot = isMainLibraryRoot();
      statusLine.textContent = `登录邮箱：${email || "未检测到"}\n路径前缀：${prefix} (${onRoot ? "主图库首页 ✅" : "非首页 ⚠️"})`;
      jumpBtn.style.display = onRoot ? "none" : "block";
      if (email && !accInput.value) {
        const saved = loadAccountMap()[email.toLowerCase()];
        if (saved) accInput.value = saved;
      }
    }

    toggleBtn.addEventListener("click", () => {
      refreshContext();
      toggleBtn.style.display = "none";
      panel.style.display = "block";
    });
    closeBtn.addEventListener("click", () => {
      panel.style.display = "none";
      toggleBtn.style.display = "inline-block";
    });

    abortBtn.addEventListener("click", () => {
      abortFlag = true;
      setLog("正在安全中止当前任务...", false);
    });

    async function runGuarded(fn) {
      if (busy) return;
      busy = true;
      abortFlag = false;
      exportBtn.disabled = true;
      exportBtn.style.opacity = "0.5";
      setCleanupButtonsEnabled(false);
      abortBtn.style.display = "block";
      try {
        await fn();
      } catch (err) {
        setLog(`❌ ${err?.message || err}`, true);
      } finally {
        busy = false;
        abortBtn.style.display = "none";
        exportBtn.disabled = false;
        exportBtn.style.opacity = "1";
        setCleanupButtonsEnabled(Boolean(loadedPlan));
      }
    }

    exportBtn.addEventListener("click", () => {
      refreshContext();
      runGuarded(() => runExport(accInput.value, setProgress, () => abortFlag));
    });

    fileInput.addEventListener("change", async () => {
      refreshContext();
      loadedPlan = null;
      setCleanupButtonsEnabled(false);
      const file = fileInput.files?.[0];
      if (!file) return;
      try {
        const parsed = JSON.parse(await file.text());
        const info = validateCleanupPlan(parsed, getSignedInEmail());
        loadedPlan = parsed;
        const r = info.byReason || {};
        planSummary.style.color = "#81c995";
        planSummary.textContent =
          `✅ 校验通过：${info.account} (${info.googleEmail})\n` +
          `待移入回收站：${info.total} 项（共 ${info.trashGb} GB，预计释放配额 ${info.reclaimGb} GB）\n` +
          `Live替静态=${r.replace_static_with_live || 0} | 碎片MOV=${r.orphan_live_mov || 0} | 洗配额=${r.reclaim_quota_dup || 0} | 精确重复=${r.early_exact_dup || 0}`;
        setCleanupButtonsEnabled(true);
        setLog(`已加载清理计划：${file.name}（${info.total} 项）`);
      } catch (err) {
        planSummary.style.color = "#f28b82";
        planSummary.textContent = `❌ 计划校验失败：${err?.message || err}`;
        setLog(`计划加载失败：${err?.message || err}`, true);
      }
    });

    albumBtn.addEventListener("click", () => {
      if (!loadedPlan) return;
      runGuarded(() => runCleanup(loadedPlan, "album", setProgress, () => abortFlag));
    });
    trashBtn.addEventListener("click", () => {
      if (!loadedPlan) return;
      runGuarded(() => runCleanup(loadedPlan, "trash", setProgress, () => abortFlag));
    });
    restoreBtn.addEventListener("click", () => {
      if (!loadedPlan) return;
      runGuarded(() => runCleanup(loadedPlan, "restore", setProgress, () => abortFlag));
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", buildUI);
  } else {
    buildUI();
  }
})();
