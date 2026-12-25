// ==UserScript==
// @name         Pixel Photo Sync — Google Photos 提取 / 跳过 / 清理一体化助手
// @namespace    https://github.com/comicchang/pixel-photo-sync
// @version      2.0.0
// @description  支持 Google Photos 多账号 (/u/0/, /u/1/, /u/2/...) 自动识别邮箱与群晖账号映射，直连群晖 Docker 局域网 API（共用单 Token 或内网免 Token）一站式完成：提取全库清单 → 自动跳过已备份 → 生成清理计划 → 待删复核相册 → 60天回收站 / 一键还原（全程免拷文件，严禁且不含永久删除接口）。
// @author       pixel-photo-sync
// @match        https://photos.google.com/*
// @grant        GM.xmlHttpRequest
// @grant        GM_xmlhttpRequest
// @grant        GM.getValue
// @grant        GM_getValue
// @grant        GM.setValue
// @grant        GM_setValue
// @grant        unsafeWindow
// @connect      192.0.2.10
// @connect      localhost
// @connect      127.0.0.1
// @connect      *
// @run-at       document-idle
// ==/UserScript==

(function () {
  "use strict";

  const pageWin = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;
  if (pageWin.__PIXEL_PHOTO_SYNC_USERSCRIPT_V2__) return;
  pageWin.__PIXEL_PHOTO_SYNC_USERSCRIPT_V2__ = true;

  const DEFAULT_API_URL = "http://192.0.2.10:8765";
  const KEY_API_URL = "pixel_sync_api_url_v2";
  const KEY_API_TOKEN = "pixel_sync_api_token_v2";
  const KEY_EMAIL_MAP = "pixel_sync_email_to_account_v1";
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  async function gmGet(key, fallback = "") {
    try {
      if (typeof GM !== "undefined" && typeof GM.getValue === "function") {
        const v = await GM.getValue(key, fallback);
        return v == null ? fallback : String(v);
      }
      if (typeof GM_getValue === "function") {
        const v = GM_getValue(key, fallback);
        return v == null ? fallback : String(v);
      }
    } catch (_) {
      // fall back to localStorage
    }
    try {
      const v = window.localStorage.getItem(key);
      return v == null ? fallback : v;
    } catch (_) {
      return fallback;
    }
  }

  async function gmSet(key, value) {
    try {
      if (typeof GM !== "undefined" && typeof GM.setValue === "function") {
        await GM.setValue(key, String(value));
        return;
      }
      if (typeof GM_setValue === "function") {
        GM_setValue(key, String(value));
        return;
      }
    } catch (_) {
      // fall back to localStorage
    }
    try {
      window.localStorage.setItem(key, String(value));
    } catch (_) {
      // ignore
    }
  }

  function gmRequest({ method, url, headers = {}, data = null, timeout = 300000 }) {
    return new Promise((resolve, reject) => {
      const reqFn =
        typeof GM !== "undefined" && typeof GM.xmlHttpRequest === "function"
          ? GM.xmlHttpRequest
          : typeof GM_xmlhttpRequest === "function"
            ? GM_xmlhttpRequest
            : null;
      if (!reqFn) {
        reject(new Error("当前脚本管理器不支持 GM.xmlHttpRequest，请使用 Tampermonkey / Violentmonkey / Greasemonkey 4+。"));
        return;
      }
      reqFn({
        method,
        url,
        headers,
        data,
        timeout,
        onload: (resp) => {
          resolve({ status: resp.status, responseText: resp.responseText || "" });
        },
        onerror: (err) => {
          reject(new Error(`无法连接群晖 API (${url})：${err?.error || "网络不可达或被插件拦截 @connect"}`));
        },
        ontimeout: () => {
          reject(new Error(`连接群晖 API 超时 (${url})`));
        },
      });
    });
  }

  function fmtSize(bytes) {
    const n = Number(bytes) || 0;
    if (n >= 1024 ** 3) return `${(n / 1024 ** 3).toFixed(2)} GB`;
    return `${(n / 1024 ** 2).toFixed(1)} MB`;
  }

  function getWiz() {
    const g = pageWin.WIZ_global_data;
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

  function getPhotosApiBase() {
    const prefix = getUserPrefix();
    return prefix ? `${prefix}/_/PhotosUi/data/batchexecute` : `/_/PhotosUi/data/batchexecute`;
  }

  async function apiCall(apiUrl, apiToken, method, path, bodyObj = null, timeout = 300000) {
    const base = String(apiUrl || DEFAULT_API_URL).trim().replace(/\/+$/, "");
    const headers = {};
    if (apiToken && String(apiToken).trim()) {
      headers.Authorization = `Bearer ${String(apiToken).trim()}`;
    }
    let data = null;
    if (bodyObj !== null) {
      headers["Content-Type"] = "application/json; charset=utf-8";
      data = typeof bodyObj === "string" ? bodyObj : JSON.stringify(bodyObj);
    }
    const resp = await gmRequest({
      method,
      url: `${base}${path}`,
      headers,
      data,
      timeout,
    });
    let parsed = null;
    try {
      parsed = resp.responseText ? JSON.parse(resp.responseText) : {};
    } catch (_) {
      throw new Error(`群晖 API 返回非 JSON (HTTP ${resp.status}): ${resp.responseText.slice(0, 160)}`);
    }
    if (resp.status < 200 || resp.status >= 300 || parsed?.ok === false) {
      throw new Error(parsed?.error || `群晖 API 错误 (HTTP ${resp.status})`);
    }
    return parsed;
  }

  async function photosRpc(rpcid, requestData, attempt = 1, retryBaseMs = 2000) {
    const g = getWiz();
    if (!g) {
      throw new Error("未检测到 Google Photos 登录态 (WIZ_global_data)，请刷新主图库页后重试。");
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
    const fetchFn = typeof pageWin.fetch === "function" ? pageWin.fetch.bind(pageWin) : window.fetch.bind(window);
    const resp = await fetchFn(`${getPhotosApiBase()}?${qs}`, {
      method: "POST",
      headers: { "content-type": "application/x-www-form-urlencoded;charset=UTF-8" },
      body,
      credentials: "include",
    });
    if (!resp.ok) {
      if (attempt < 4 && (resp.status === 429 || resp.status >= 500)) {
        await sleep(retryBaseMs * attempt);
        return photosRpc(rpcid, requestData, attempt + 1, retryBaseMs);
      }
      throw new Error(`Google Photos RPC ${rpcid} HTTP ${resp.status}`);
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
      throw new Error("清理计划不是有效 JSON 对象。");
    }
    if (!Array.isArray(plan.trash_dedup_keys) || !Array.isArray(plan.trash_media_keys) || !Array.isArray(plan.actions)) {
      throw new Error("清理计划缺少 trash_dedup_keys / trash_media_keys / actions 数组。");
    }
    const maxAgeDays = Number(plan.max_age_days);
    const genEpoch = Number(plan.generated_epoch);
    if (!Number.isFinite(maxAgeDays) || maxAgeDays <= 0 || maxAgeDays > 30 || !Number.isFinite(genEpoch) || genEpoch <= 0) {
      throw new Error(`清理计划缺少有效时间戳/有效期字段 (generated_epoch=${plan.generated_epoch})。`);
    }
    const ageDays = (Date.now() / 1000 - genEpoch) / 86400;
    if (ageDays < -0.5 || ageDays > maxAgeDays) {
      throw new Error(`清理计划已过期 (${ageDays.toFixed(1)} 天，允许 <= ${maxAgeDays} 天)，请重新提取清单！`);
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
      throw new Error(`源云端清单已过期 (${invAgeDays.toFixed(1)} 天，允许 <= ${maxAgeDays} 天)，请重新提取！`);
    }
    const expectedTotal = Number(plan.summary?.total_to_trash ?? -1);
    if (
      expectedTotal < 0 ||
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
      throw new Error(`账号邮箱校验缺失：plan="${planEmail || "空"}", 当前登录="${signedInEmail || "空"}"。`);
    }
    if (signedInEmail.toLowerCase() !== planEmail.toLowerCase()) {
      throw new Error(
        `账号邮箱不匹配！当前标签页登录 "${signedInEmail}"，但计划归属 "${planEmail}" (${plan.account})。请切到对应账号标签页！`
      );
    }
    return {
      account: String(plan.account || ""),
      googleEmail: planEmail,
      total: expectedTotal,
      manualReview: Number(plan.summary?.manual_review_only || 0),
      byReason: plan.summary?.by_reason || {},
      reclaimSize: fmtSize(plan.summary?.reclaim_quota_bytes || 0),
      trashSize: fmtSize(plan.summary?.total_trash_bytes || 0),
    };
  }

  async function extractCloudInventory(accountLabel, onProgress, shouldAbort) {
    if (!isMainLibraryRoot()) {
      throw new Error(`请先切换到当前账号的主图库首页 (${getUserPrefix() || ""}/) 再提取，当前路径为 ${window.location.pathname}`);
    }
    const signedInEmail = getSignedInEmail();
    if (!signedInEmail) {
      throw new Error("无法读取当前登录 Google 邮箱 (WIZ_global_data.oPEP7c)，请刷新页面后重试。");
    }
    const cleanAccount = String(accountLabel || "").trim();
    if (!/^[A-Za-z0-9_-]+$/.test(cleanAccount)) {
      throw new Error("当前 Google 邮箱未匹配到本地账号，请检查群晖 profiles.json 或离线模式账号名。");
    }

    const itemsByKey = new Map();
    const seenPageIds = new Set();
    let pageId = null;
    let pageNum = 0;

    onProgress(4, `开始只读扫描图库 (${cleanAccount} ↔ ${signedInEmail})...`);
    while (true) {
      if (shouldAbort()) throw new Error("已手动取消提取。");
      pageNum += 1;
      const data = await photosRpc("lcxiM", [pageId, null, 500, null, 1, 3], 1, 2000);
      if (!Array.isArray(data)) {
        throw new Error(`lcxiM 第 ${pageNum} 页返回结构异常，中止提取。`);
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
      onProgress(Math.min(42, 4 + Math.floor(pageNum * 0.6)), `索引第 ${pageNum} 页完成，已收集 ${itemsByKey.size} 条...`);
      const nextPage = data[1] || null;
      if (list.length === 0 && nextPage) {
        throw new Error(`lcxiM 第 ${pageNum} 页返回空列表但仍有 nextPage，拒绝静默截断。`);
      }
      if (!nextPage) break;
      if (seenPageIds.has(nextPage)) {
        throw new Error(`lcxiM 检测到重复 pageId，中止防止死循环。`);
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
      if (shouldAbort()) throw new Error("已手动取消提取。");
      const chunk = allKeys.slice(i, i + BATCH);
      const req = [[[chunk.map((k) => [k])], [emptyFlags]]];
      const resp = await photosRpc("EWgK9e", req, 1, 2000);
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
      const pct = 45 + Math.round((done / Math.max(1, allKeys.length)) * 43);
      onProgress(pct, `详情补齐：${done} / ${allKeys.length}（已补齐 ${enrichedCount}）`);
      await sleep(350);
    }

    if (allKeys.length > 0 && enrichedCount < allKeys.length * 0.95) {
      throw new Error(`详情补齐严重缺失 (${enrichedCount}/${allKeys.length})，拒绝提交残缺清单。`);
    }

    return {
      account: cleanAccount,
      google_email: signedInEmail,
      source_path: window.location.pathname,
      exported_at: new Date().toISOString(),
      total: itemsByKey.size,
      enriched: enrichedCount,
      items: Array.from(itemsByKey.values()),
    };
  }

  function downloadJson(payload) {
    const filename = `cloud_inventory_${payload.account}_${new Date().toISOString().slice(0, 10)}.json`;
    const blob = new Blob([JSON.stringify(payload)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
    return filename;
  }

  async function runCleanup(plan, mode, onProgress, shouldAbort) {
    if (!isMainLibraryRoot()) {
      throw new Error(`请先切换到当前账号主图库首页 (${getUserPrefix() || ""}/) 再执行清理。`);
    }
    const signedInEmail = getSignedInEmail();
    const info = validateCleanupPlan(plan, signedInEmail);
    if (info.total <= 0) {
      onProgress(100, "当前没有待移入回收站的项目（0 项）。");
      return;
    }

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
      const created = await photosRpc("OXvT9d", [albumName, null, 2], 1, 3000);
      const albumKey = created?.[0]?.[0];
      if (typeof albumKey !== "string" || !albumKey) {
        throw new Error(`创建待审相册失败: ${JSON.stringify(created).slice(0, 200)}`);
      }
      const keys = plan.trash_media_keys;
      for (let i = 0; i < keys.length; i += 200) {
        if (shouldAbort()) throw new Error("已手动中止加入相册。");
        const batch = keys.slice(i, i + 200);
        const res = await photosRpc("E1Cajb", [batch, albumKey], 1, 3000);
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
          `⚠️ 账号与相册复核确认！\n当前浏览器登录：${signedInEmail}\n计划目标账号：${info.account}\n共 ${keys.length} 项将执行【${actionLabel}】。\n${mode === "trash" ? "请确保已通过「待删复核相册」目视抽查无误（60 天内可随时一键还原）。" : ""}\n是否继续？`
        )
      ) {
        onProgress(0, `已取消【${actionLabel}】。`);
        return;
      }
      for (let i = 0; i < keys.length; i += 100) {
        if (shouldAbort()) throw new Error(`已手动中止【${actionLabel}】（已完成前 ${i} 项）。`);
        const batch = keys.slice(i, i + 100);
        const req = mode === "trash" ? [null, 1, batch, 3] : [null, 3, batch, 2];
        const res = await photosRpc("XwAOJf", req, 1, 3000);
        if (!Array.isArray(res) || res.length === 0) {
          throw new Error(`XwAOJf (${actionLabel}) 批次 ${i}-${i + batch.length} 响应异常，已中止！`);
        }
        const done = Math.min(i + 100, keys.length);
        onProgress(Math.round((done / keys.length) * 100), `${actionLabel}已确认：${done} / ${keys.length}`);
        await sleep(1500);
      }
      onProgress(100, `✅ 全部 ${keys.length} 项【${actionLabel}】已完成！刷新页面即可看到回收站变化。`);
      return;
    }

    throw new Error(`未知清理模式: ${mode}`);
  }

  // ===== Floating UI (DOM-only, zero innerHTML) =====
  async function buildUI() {
    if (document.getElementById("pixel-sync-root")) return;

    let apiUrl = await gmGet(KEY_API_URL, DEFAULT_API_URL);
    let apiToken = await gmGet(KEY_API_TOKEN, "");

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
      width: "390px",
      maxHeight: "86vh",
      overflowY: "auto",
      background: "#202124",
      border: "1px solid #3c4043",
      borderRadius: "12px",
      padding: "14px",
      boxShadow: "0 10px 34px rgba(0,0,0,0.55)",
    });

    // Header
    const header = document.createElement("div");
    Object.assign(header.style, {
      display: "flex",
      justifyContent: "space-between",
      alignItems: "center",
      marginBottom: "10px",
    });
    const title = document.createElement("div");
    title.textContent = "Pixel Photo Sync v2";
    title.style.fontWeight = "700";
    title.style.fontSize = "14px";
    const hdrActions = document.createElement("div");
    Object.assign(hdrActions.style, { display: "flex", gap: "8px", alignItems: "center" });

    function mkIconBtn(txt, tip) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = txt;
      b.title = tip;
      Object.assign(b.style, {
        background: "transparent",
        border: "none",
        color: "#9aa0a6",
        fontSize: "15px",
        cursor: "pointer",
        padding: "2px 4px",
      });
      return b;
    }

    const refreshBtn = mkIconBtn("↻", "刷新群晖状态与多账号映射");
    const settingsBtn = mkIconBtn("⚙️", "配置群晖 API 地址与共享 Token");
    const closeBtn = mkIconBtn("✕", "收起面板");
    hdrActions.append(refreshBtn, settingsBtn, closeBtn);
    header.append(title, hdrActions);

    // Settings drawer
    const settingsBox = document.createElement("div");
    Object.assign(settingsBox.style, {
      display: "none",
      background: "#2d2e31",
      borderRadius: "8px",
      padding: "10px",
      marginBottom: "10px",
    });
    const urlInput = document.createElement("input");
    urlInput.type = "text";
    urlInput.value = apiUrl;
    urlInput.placeholder = "群晖 API 地址，如 http://192.0.2.10:8765";
    const tokenInput = document.createElement("input");
    tokenInput.type = "password";
    tokenInput.value = apiToken;
    tokenInput.placeholder = "共享 API Token（内网免 Token 模式可留空）";
    for (const inp of [urlInput, tokenInput]) {
      Object.assign(inp.style, {
        width: "100%",
        boxSizing: "border-box",
        padding: "7px 8px",
        marginBottom: "6px",
        borderRadius: "6px",
        border: "1px solid #5f6368",
        background: "#202124",
        color: "#e8eaed",
        fontSize: "12px",
      });
    }
    const saveCfgBtn = document.createElement("button");
    saveCfgBtn.type = "button";
    saveCfgBtn.textContent = "保存设置（所有 Google 账号共用）";
    Object.assign(saveCfgBtn.style, {
      width: "100%",
      padding: "7px",
      borderRadius: "6px",
      border: "none",
      background: "#1a73e8",
      color: "#fff",
      fontWeight: "600",
      cursor: "pointer",
      fontSize: "12px",
    });
    settingsBox.append(urlInput, tokenInput, saveCfgBtn);

    // Account + Server status card
    const statusCard = document.createElement("div");
    Object.assign(statusCard.style, {
      background: "#2d2e31",
      borderRadius: "8px",
      padding: "9px 10px",
      marginBottom: "8px",
      lineHeight: "1.5",
      fontSize: "12px",
      whiteSpace: "pre-wrap",
      wordBreak: "break-word",
    });

    const jumpBtn = document.createElement("button");
    jumpBtn.type = "button";
    jumpBtn.textContent = "跳转到当前账号主图库首页";
    Object.assign(jumpBtn.style, {
      display: "none",
      width: "100%",
      marginBottom: "8px",
      padding: "7px",
      borderRadius: "6px",
      border: "1px solid #fbbc04",
      background: "#3b3214",
      color: "#fde293",
      cursor: "pointer",
      fontWeight: "600",
      fontSize: "12px",
    });
    jumpBtn.addEventListener("click", () => {
      window.location.href = `${getUserPrefix() || ""}/`;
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
      Object.assign(lbl.style, { fontWeight: "600", marginBottom: "7px", color: "#8ab4f8", fontSize: "12.5px" });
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

    function setBtnEnabled(btn, enabled) {
      btn.disabled = !enabled;
      btn.style.opacity = enabled ? "1" : "0.42";
      btn.style.cursor = enabled ? "pointer" : "not-allowed";
    }

    // Section 1: Extract + Upload + Import Skip
    const secExtract = mkSection("① 提取云端清单 → 直传群晖跳过已备份");
    const skipQuotaLabel = document.createElement("label");
    Object.assign(skipQuotaLabel.style, {
      display: "flex",
      alignItems: "center",
      gap: "6px",
      marginBottom: "7px",
      fontSize: "12px",
      color: "#bdc1c6",
      cursor: "pointer",
    });
    const skipQuotaChk = document.createElement("input");
    skipQuotaChk.type = "checkbox";
    skipQuotaChk.checked = false;
    skipQuotaLabel.append(skipQuotaChk, document.createTextNode("同时跳过「占空间」旧照（不勾选则保留经 Pixel 洗白零配额）"));

    const extractSyncBtn = mkBtn("提取并直传群晖预检（免拷文件）", "#1a73e8");
    const applySkipBtn = mkBtn("应用跳过标记到群晖 SQLite", "#188038");
    setBtnEnabled(applySkipBtn, false);

    const importSummaryBox = document.createElement("div");
    Object.assign(importSummaryBox.style, {
      display: "none",
      background: "#2d2e31",
      borderRadius: "6px",
      padding: "7px 9px",
      marginBottom: "6px",
      fontSize: "12px",
      lineHeight: "1.45",
      whiteSpace: "pre-wrap",
      color: "#81c995",
    });

    const dlOnlyBtn = mkBtn("仅下载本地 .json 备份（可选）", "#3c4043");
    secExtract.append(skipQuotaLabel, extractSyncBtn, importSummaryBox, applySkipBtn, dlOnlyBtn);

    // Section 2 & 3: Pull Cleanup Plan + Execute Cleanup
    const secClean = mkSection("② 拉取清理计划 & ③ 分批清理重复/旧静态图");
    const pullPlanBtn = mkBtn("从群晖生成并拉取清理计划", "#7b1fa2");

    const planSummaryBox = document.createElement("div");
    Object.assign(planSummaryBox.style, {
      background: "#2d2e31",
      borderRadius: "6px",
      padding: "7px 9px",
      marginBottom: "7px",
      fontSize: "12px",
      color: "#bdc1c6",
      lineHeight: "1.45",
      whiteSpace: "pre-wrap",
      maxHeight: "150px",
      overflowY: "auto",
    });
    planSummaryBox.textContent = "点击上方按钮直接从群晖拉取当前账号清理计划（基于最近已上传的清单）。";

    const albumBtn = mkBtn("① 生成待删复核相册（0 删除风险）", "#188038");
    const trashBtn = mkBtn("② 移入 60 天回收站（可还原）", "#d93025");
    const restoreBtn = mkBtn("③ 从回收站一键还原", "#5f6368");
    for (const b of [albumBtn, trashBtn, restoreBtn]) setBtnEnabled(b, false);

    // Collapsible offline file fallback
    const offlineDetails = document.createElement("details");
    offlineDetails.style.marginTop = "4px";
    const offlineSum = document.createElement("summary");
    offlineSum.textContent = "离线兜底：手动选择本地 cleanup_plan_*.json";
    Object.assign(offlineSum.style, { fontSize: "11.5px", color: "#9aa0a6", cursor: "pointer" });
    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.accept = ".json,application/json";
    Object.assign(fileInput.style, { width: "100%", marginTop: "6px", color: "#bdc1c6", fontSize: "11.5px" });
    offlineDetails.append(offlineSum, fileInput);

    secClean.append(pullPlanBtn, planSummaryBox, albumBtn, trashBtn, restoreBtn, offlineDetails);

    // Progress + Abort + Log
    const progWrap = document.createElement("div");
    Object.assign(progWrap.style, { marginTop: "10px", borderTop: "1px solid #3c4043", paddingTop: "8px" });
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

    panel.append(header, settingsBox, statusCard, jumpBtn, secExtract, secClean, progWrap);
    root.append(toggleBtn, panel);
    document.body.appendChild(root);

    let busy = false;
    let abortFlag = false;
    let matchedAccount = null; // { name, google_email, ... } from /api/v1/status
    let loadedPlan = null;
    let apiOnline = false;

    function setLog(msg, isErr = false) {
      logBox.style.color = isErr ? "#f28b82" : "#bdc1c6";
      logBox.textContent = msg;
      console[isErr ? "error" : "log"]("[pixel-sync]", msg);
    }

    function setProgress(pct, msg) {
      barFill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
      setLog(msg, false);
    }

    function updateButtonsState() {
      const canApiAcc = !busy && apiOnline && Boolean(matchedAccount);
      const hasPlan = !busy && Boolean(loadedPlan) && Number(loadedPlan?.summary?.total_to_trash || 0) > 0;
      setBtnEnabled(extractSyncBtn, canApiAcc);
      setBtnEnabled(applySkipBtn, canApiAcc && Boolean(matchedAccount?.latest_inventory_exported_at || importSummaryBox.style.display !== "none"));
      setBtnEnabled(pullPlanBtn, canApiAcc);
      setBtnEnabled(dlOnlyBtn, !busy);
      for (const b of [albumBtn, trashBtn, restoreBtn]) setBtnEnabled(b, hasPlan);
    }

    function renderPlanPreview(planObj) {
      const info = validateCleanupPlan(planObj, getSignedInEmail());
      loadedPlan = planObj;
      const r = info.byReason || {};
      const lines = [
        `✅ 清理计划已校验：${info.account} (${info.googleEmail})`,
        `待移入 60 天回收站：${info.total} 项（体积 ${info.trashSize}，预计释放配额 ${info.reclaimSize}，人工复核池 ${info.manualReview} 项）`,
        `Live替静态=${r.replace_static_with_live || 0} | 碎片MOV=${r.orphan_live_mov || 0} | 洗配额=${r.reclaim_quota_dup || 0} | 精确重复=${r.early_exact_dup || 0}`,
      ];
      const samples = (planObj.actions || []).slice(0, 8);
      if (samples.length > 0) {
        lines.push("--- 前几条抽查（保留 ← 替换旧项） ---");
        for (const a of samples) {
          lines.push(`• [${a.reason}] 保留 ${a.keep?.fileName || "?"} ← 删 ${a.trash?.fileName || "?"}`);
        }
      }
      planSummaryBox.style.color = info.total > 0 ? "#81c995" : "#bdc1c6";
      planSummaryBox.textContent = lines.join("\n");
      updateButtonsState();
    }

    function renderImportSummary(imp, applied) {
      importSummaryBox.style.display = "block";
      importSummaryBox.style.color = applied ? "#81c995" : "#fde293";
      importSummaryBox.textContent =
        `${applied ? "✅ 已应用跳过标记" : "🔍 预检结果（尚未写入）"} [${imp.account}]:\n` +
        `自动跳过：${imp.total_skipped} 项（省 ${fmtSize(imp.saved_bytes)}；动态 ${imp.skip_cloud_live} + 原片 ${imp.skip_cloud_exact}）\n` +
        `保留待传：旧静态升Live ${imp.keep_to_replace_static} | 洗配额 ${imp.keep_to_reclaim_quota} | 新照 ${imp.keep_new}`;
    }

    async function refreshStatus() {
      const email = getSignedInEmail();
      const prefix = getUserPrefix() || "/";
      const onRoot = isMainLibraryRoot();
      jumpBtn.style.display = onRoot ? "none" : "block";
      matchedAccount = null;
      apiOnline = false;

      if (!email) {
        statusCard.style.color = "#f28b82";
        statusCard.textContent = `⚠️ 未检测到 Google Photos 登录态 (路径 ${prefix})，请刷新主图库页。`;
        updateButtonsState();
        return;
      }

      statusCard.style.color = "#bdc1c6";
      statusCard.textContent = `当前标签页：${email} (${prefix})\n正在连接群晖 ${apiUrl} ...`;
      try {
        const st = await apiCall(apiUrl, apiToken, "GET", "/api/v1/status?with_device=1", null, 15000);
        apiOnline = true;
        const acc = (st.accounts || []).find((a) => String(a.google_email || "").toLowerCase() === email.toLowerCase()) || null;
        matchedAccount = acc;

        if (!acc) {
          const known = (st.accounts || []).map((a) => `${a.name}:${a.google_email}`).join(", ");
          statusCard.style.color = "#f28b82";
          statusCard.textContent =
            `⚠️ 多账号防串号拦截！\n当前标签页邮箱：${email} (${prefix})\n群晖 profiles.json 中未配置此邮箱（已配置：${known || "无"}）。`;
          updateButtonsState();
          return;
        }

        const dev = st.device || {};
        const pool = st.pool || {};
        const ab = st.active_batch;
        const devText =
          dev.state === "ready"
            ? `Pixel XL 剩 ${dev.free_mb}MB | ${dev.battery_level}% (${Number(dev.battery_temp_c || 0).toFixed(1)}°C)`
            : `Pixel 状态: ${dev.state || "未知"}`;
        const poolText = ab
          ? `运行中 [${ab.account}] ${ab.status} (${ab.item_count}项 / ${fmtSize(ab.total_bytes)})`
          : `空闲（目标池 ${fmtSize(pool.target_bytes)}）`;
        statusCard.style.color = "#e8eaed";
        statusCard.textContent =
          `✅ 自动匹配账号：${acc.name} ↔ ${email} (${prefix})\n` +
          `待传：${acc.pending_count} 项 (${fmtSize(acc.pending_bytes)}) | 已备份：${acc.backed_up_count} (${fmtSize(acc.backed_up_bytes)})\n` +
          `已跳过：${acc.skipped_cloud_count} (${fmtSize(acc.skipped_cloud_bytes)}) | 最近清单：${acc.latest_inventory_exported_at ? acc.latest_inventory_exported_at.slice(0, 16).replace("T", " ") + "Z" : "无"}\n` +
          `池子：${poolText}\n设备：${devText}`;
        setLog(`已连接群晖 API，锁定当前账号 [${acc.name}]。`);
      } catch (err) {
        statusCard.style.color = "#fde293";
        statusCard.textContent =
          `当前标签页：${email} (${prefix} ${onRoot ? "首页 ✅" : "非首页 ⚠️"})\n` +
          `⚠️ 未连通群晖 API (${apiUrl})：${err?.message || err}\n可点右上角 ⚙️ 检查地址/Token，或使用下方离线导出/文件选择。`;
        setLog(`群晖 API 未连通：${err?.message || err}`, true);
      }
      updateButtonsState();
    }

    async function runGuarded(fn) {
      if (busy) return;
      busy = true;
      abortFlag = false;
      abortBtn.style.display = "block";
      updateButtonsState();
      try {
        await fn();
      } catch (err) {
        setLog(`❌ ${err?.message || err}`, true);
      } finally {
        busy = false;
        abortBtn.style.display = "none";
        updateButtonsState();
      }
    }

    toggleBtn.addEventListener("click", () => {
      toggleBtn.style.display = "none";
      panel.style.display = "block";
      refreshStatus();
    });
    closeBtn.addEventListener("click", () => {
      panel.style.display = "none";
      toggleBtn.style.display = "inline-block";
    });
    refreshBtn.addEventListener("click", () => {
      if (!busy) refreshStatus();
    });
    settingsBtn.addEventListener("click", () => {
      settingsBox.style.display = settingsBox.style.display === "none" ? "block" : "none";
    });
    saveCfgBtn.addEventListener("click", async () => {
      apiUrl = urlInput.value.trim() || DEFAULT_API_URL;
      apiToken = tokenInput.value.trim();
      await gmSet(KEY_API_URL, apiUrl);
      await gmSet(KEY_API_TOKEN, apiToken);
      settingsBox.style.display = "none";
      setLog("已保存群晖 API 配置（全部 Google 账号共用）。");
      await refreshStatus();
    });
    abortBtn.addEventListener("click", () => {
      abortFlag = true;
      setLog("正在安全中止当前任务...");
    });

    // ① Extract -> Upload directly to Synology -> Dry-run import preview
    extractSyncBtn.addEventListener("click", () => {
      if (!matchedAccount) return;
      runGuarded(async () => {
        const payload = await extractCloudInventory(matchedAccount.name, setProgress, () => abortFlag);
        setProgress(92, `提取完成（${payload.total} 条），正在直传群晖并计算跳过预检...`);
        const skipQ = skipQuotaChk.checked ? "1" : "0";
        const resp = await apiCall(
          apiUrl,
          apiToken,
          "POST",
          `/api/v1/inventory?apply=0&skip_quota_consuming=${skipQ}`,
          payload,
          600000
        );
        renderImportSummary(resp.import_result, false);
        setProgress(100, `✅ 清单已直传群晖 (${resp.saved_file}) 并完成预检！可点「应用跳过标记」或「拉取清理计划」。`);
        await refreshStatus();
      });
    });

    // Apply skip markers on Synology SQLite
    applySkipBtn.addEventListener("click", () => {
      if (!matchedAccount) return;
      runGuarded(async () => {
        const email = getSignedInEmail();
        setProgress(40, `正在群晖写入 [${matchedAccount.name}] 跳过标记...`);
        const resp = await apiCall(apiUrl, apiToken, "POST", "/api/v1/import-apply", {
          account: matchedAccount.name,
          google_email: email,
          skip_quota_consuming: Boolean(skipQuotaChk.checked),
        });
        renderImportSummary(resp.import_result, true);
        setProgress(100, `✅ 已生效！[${matchedAccount.name}] 共跳过 ${resp.import_result.total_skipped} 项，省下 ${fmtSize(resp.import_result.saved_bytes)}。`);
        await refreshStatus();
      });
    });

    // Optional offline local download
    dlOnlyBtn.addEventListener("click", () => {
      runGuarded(async () => {
        const email = getSignedInEmail();
        let accName = matchedAccount?.name || "";
        if (!accName) {
          let saved = "";
          try {
            const m = JSON.parse(await gmGet(KEY_EMAIL_MAP, "{}"));
            saved = m[email.toLowerCase()] || "";
          } catch (_) {
            saved = "";
          }
          accName = (window.prompt(`当前邮箱：${email}\n请输入本地账号名（如 alice 或 bob）：`, saved) || "").trim();
          if (!accName) throw new Error("已取消导出。");
        }
        const payload = await extractCloudInventory(accName, setProgress, () => abortFlag);
        const fname = downloadJson(payload);
        setProgress(100, `✅ 本地备份已下载：${fname}（${payload.total} 条）。`);
      });
    });

    // ② Pull cleanup plan directly from Synology
    pullPlanBtn.addEventListener("click", () => {
      if (!matchedAccount) return;
      runGuarded(async () => {
        const email = getSignedInEmail();
        setProgress(35, `正在让群晖生成 [${matchedAccount.name}] 清理计划...`);
        const resp = await apiCall(apiUrl, apiToken, "POST", "/api/v1/plan-cleanup", {
          account: matchedAccount.name,
          google_email: email,
        });
        renderPlanPreview(resp.plan);
        setProgress(100, `✅ 已拉取 [${matchedAccount.name}] 清理计划（共 ${resp.summary?.total_to_trash || 0} 项）。`);
      });
    });

    // Offline file picker fallback
    fileInput.addEventListener("change", async () => {
      loadedPlan = null;
      updateButtonsState();
      const file = fileInput.files?.[0];
      if (!file) return;
      try {
        const parsed = JSON.parse(await file.text());
        renderPlanPreview(parsed);
        setLog(`已从本地加载清理计划：${file.name}`);
      } catch (err) {
        planSummaryBox.style.color = "#f28b82";
        planSummaryBox.textContent = `❌ 计划校验失败：${err?.message || err}`;
        setLog(`本地计划加载失败：${err?.message || err}`, true);
      }
    });

    // ③ Execute cleanup (album -> trash -> restore)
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
