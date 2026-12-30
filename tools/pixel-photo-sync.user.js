// ==UserScript==
// @name         Pixel Photo Sync — Google Photos 极简同步与清理助手
// @namespace    https://github.com/comicchang/pixel-photo-sync
// @version      2.4.0
// @description  支持断点续扫 + 本地详情缓存增量提速 + 近 30 天 NAS 已删 5 秒秒扫同步进回收站 + 免重扫自动加载缓存计划：① 同步清理近 30 天群晖已删照片 → ② 增量/断点续扫清理重复或洗配额。
// @author       pixel-photo-sync
// @license      LicenseRef-MITNC-1.0
// @homepageURL  https://github.com/comicchang/pixel-photo-sync
// @supportURL   https://github.com/comicchang/pixel-photo-sync/issues
// @downloadURL  https://raw.githubusercontent.com/comicchang/pixel-photo-sync/main/tools/pixel-photo-sync.user.js
// @updateURL    https://raw.githubusercontent.com/comicchang/pixel-photo-sync/main/tools/pixel-photo-sync.user.js
// @match        https://photos.google.com/*
// @grant        GM.xmlHttpRequest
// @grant        GM_xmlHttpRequest
// @grant        GM.getValue
// @grant        GM_getValue
// @grant        GM.setValue
// @grant        GM_setValue
// @grant        unsafeWindow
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

  const DEFAULT_API_URL = "";
  const KEY_API_URL = "pixel_sync_api_url_v2";
  const KEY_API_TOKEN = "pixel_sync_api_token_v2";
  const KEY_LAST_TRASHED_PREFIX = "pixel_sync_last_trashed_v2_";
  const IDB_NAME = "pixel_photo_sync_cache_v1";
  const IDB_STORE_ENRICH = "enriched_meta";
  const IDB_STORE_CKPT = "scan_checkpoints";
  const CHECKPOINT_MAX_AGE_MS = 24 * 3600 * 1000;
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

  function openCacheDb() {
    return new Promise((resolve) => {
      try {
        if (typeof indexedDB === "undefined") {
          resolve(null);
          return;
        }
        const req = indexedDB.open(IDB_NAME, 1);
        req.onupgradeneeded = () => {
          const db = req.result;
          if (!db.objectStoreNames.contains(IDB_STORE_ENRICH)) {
            db.createObjectStore(IDB_STORE_ENRICH);
          }
          if (!db.objectStoreNames.contains(IDB_STORE_CKPT)) {
            db.createObjectStore(IDB_STORE_CKPT);
          }
        };
        req.onsuccess = () => resolve(req.result);
        req.onerror = () => resolve(null);
      } catch (_) {
        resolve(null);
      }
    });
  }

  async function idbGet(storeName, key) {
    const db = await openCacheDb();
    if (!db) return null;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(storeName, "readonly");
        const req = tx.objectStore(storeName).get(key);
        req.onsuccess = () => resolve(req.result ?? null);
        req.onerror = () => resolve(null);
      } catch (_) {
        resolve(null);
      }
    });
  }

  async function idbPut(storeName, key, val) {
    const db = await openCacheDb();
    if (!db) return;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(storeName, "readwrite");
        tx.objectStore(storeName).put(val, key);
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
      } catch (_) {
        resolve();
      }
    });
  }

  async function idbDelete(storeName, key) {
    const db = await openCacheDb();
    if (!db) return;
    return new Promise((resolve) => {
      try {
        const tx = db.transaction(storeName, "readwrite");
        tx.objectStore(storeName).delete(key);
        tx.oncomplete = () => resolve();
        tx.onerror = () => resolve();
      } catch (_) {
        resolve();
      }
    });
  }

  async function loadEnrichCacheMap(email) {
    const raw = await idbGet(IDB_STORE_ENRICH, String(email || "").toLowerCase());
    if (!raw || typeof raw !== "object" || !raw.entries || typeof raw.entries !== "object") {
      return {};
    }
    return raw.entries;
  }

  async function saveEnrichCacheMap(email, entries) {
    await idbPut(IDB_STORE_ENRICH, String(email || "").toLowerCase(), {
      updatedAt: Date.now(),
      entries,
    });
  }

  async function loadScanCheckpoint(email) {
    const ckpt = await idbGet(IDB_STORE_CKPT, String(email || "").toLowerCase());
    if (!ckpt || typeof ckpt !== "object") return null;
    if (!ckpt.updatedAt || Date.now() - ckpt.updatedAt > CHECKPOINT_MAX_AGE_MS) {
      await idbDelete(IDB_STORE_CKPT, String(email || "").toLowerCase());
      return null;
    }
    if (!Array.isArray(ckpt.items)) return null;
    return ckpt;
  }

  async function saveScanCheckpoint(email, ckpt) {
    await idbPut(IDB_STORE_CKPT, String(email || "").toLowerCase(), {
      ...ckpt,
      updatedAt: Date.now(),
    });
  }

  async function clearScanCheckpoint(email) {
    await idbDelete(IDB_STORE_CKPT, String(email || "").toLowerCase());
  }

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
      // fallback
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
      // fallback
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
        onload: (resp) => resolve({ status: resp.status, responseText: resp.responseText || "" }),
        onerror: (err) => reject(new Error(`无法连接群晖 API (${url})：${err?.error || "网络不可达或未允许 @connect"}`)),
        ontimeout: () => reject(new Error(`连接群晖 API 超时 (${url})`)),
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
    if (!base) {
      throw new Error("请先点右上角 ⚙️ 填写 NAS API 地址（例如 http://192.0.2.10:8765）");
    }
    const headers = {};
    if (apiToken && String(apiToken).trim()) {
      headers.Authorization = `Bearer ${String(apiToken).trim()}`;
    }
    let data = null;
    if (bodyObj !== null) {
      headers["Content-Type"] = "application/json; charset=utf-8";
      data = typeof bodyObj === "string" ? bodyObj : JSON.stringify(bodyObj);
    }
    const resp = await gmRequest({ method, url: `${base}${path}`, headers, data, timeout });
    let parsed = null;
    try {
      parsed = resp.responseText ? JSON.parse(resp.responseText) : {};
    } catch (_) {
      throw new Error(`群晖 API 返回非 JSON (HTTP ${resp.status}): ${resp.responseText.slice(0, 140)}`);
    }
    if (resp.status < 200 || resp.status >= 300 || parsed?.ok === false) {
      throw new Error(parsed?.error || `群晖 API 错误 (HTTP ${resp.status})`);
    }
    return parsed;
  }

  async function photosRpc(rpcid, requestData, attempt = 1, retryBaseMs = 2000) {
    const g = getWiz();
    if (!g) throw new Error("未检测到 Google Photos 登录态，请刷新页面后重试。");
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
      throw new Error(`RPC ${rpcid} 登录态可能已过期，请刷新页面后重试。`);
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
          throw new Error(`RPC ${rpcid} 服务端拒绝 (code=${chunk[5]})`);
        }
        if (chunk[0] === "wrb.fr" && chunk[1] === rpcid) {
          if (typeof chunk[2] !== "string") {
            throw new Error(`RPC ${rpcid} 响应载荷为空`);
          }
          return JSON.parse(chunk[2]);
        }
      }
    }
    throw new Error(`RPC ${rpcid} 未收到有效响应`);
  }

  function validateCleanupPlan(plan, signedInEmail) {
    if (!plan || typeof plan !== "object") throw new Error("清理计划格式无效。");
    if (!Array.isArray(plan.trash_dedup_keys) || !Array.isArray(plan.trash_media_keys) || !Array.isArray(plan.actions)) {
      throw new Error("清理计划缺少必要键数组。");
    }
    const maxAgeDays = Number(plan.max_age_days);
    const genEpoch = Number(plan.generated_epoch);
    if (!Number.isFinite(maxAgeDays) || maxAgeDays <= 0 || maxAgeDays > 30 || !Number.isFinite(genEpoch) || genEpoch <= 0) {
      throw new Error("清理计划缺少有效时间戳。");
    }
    const ageDays = (Date.now() / 1000 - genEpoch) / 86400;
    if (ageDays < -0.5 || ageDays > maxAgeDays) {
      throw new Error(`清理计划已过期 (${ageDays.toFixed(1)} 天)，请重新点「一键扫描同步」。`);
    }
    const invMs = Date.parse(plan.inventory_exported_at || "");
    if (!Number.isFinite(invMs) || (Date.now() - invMs) / (86400 * 1000) > maxAgeDays) {
      throw new Error("源清单已过期，请重新点「一键扫描同步」。");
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
      throw new Error("清理计划键集合校验失败。");
    }
    for (let i = 0; i < expectedTotal; i += 1) {
      if (plan.actions[i]?.trash?.mediaKey !== plan.trash_media_keys[i] || plan.actions[i]?.trash?.dedupKey !== plan.trash_dedup_keys[i]) {
        throw new Error(`第 ${i} 项键不一致，拒绝执行。`);
      }
    }
    const planEmail = String(plan.google_email || "").trim();
    if (!planEmail || !signedInEmail || signedInEmail.toLowerCase() !== planEmail.toLowerCase()) {
      throw new Error(`账号不匹配：当前登录 "${signedInEmail || "空"}"，计划归属 "${planEmail || "空"}"。`);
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

  async function extractCloudInventory(accountLabel, onProgress, shouldAbort, opts = {}) {
    if (!isMainLibraryRoot()) {
      throw new Error(`请先点黄色按钮回到主图库首页 (${getUserPrefix() || ""}/) 再扫描。`);
    }
    const signedInEmail = getSignedInEmail();
    if (!signedInEmail) throw new Error("未读取到当前登录邮箱，请刷新页面。");
    const cleanAccount = String(accountLabel || "").trim();
    if (!/^[A-Za-z0-9_-]+$/.test(cleanAccount)) throw new Error("当前邮箱未匹配到本地账号。");

    const forceFull = Boolean(opts.forceFull);
    const resumeCkpt = !forceFull && opts.resumeCheckpoint ? opts.resumeCheckpoint : null;
    const enrichCache = forceFull ? {} : await loadEnrichCacheMap(signedInEmail);

    const itemsByKey = new Map();
    const seenPageIds = new Set();
    let pageId = null;
    let pageNum = 0;
    let indexDone = false;

    if (resumeCkpt && resumeCkpt.account === cleanAccount) {
      for (const it of resumeCkpt.items || []) {
        if (it && it.mediaKey) itemsByKey.set(it.mediaKey, it);
      }
      for (const pid of resumeCkpt.seenPageIds || []) seenPageIds.add(pid);
      pageId = resumeCkpt.pageId || null;
      pageNum = Number(resumeCkpt.pageNum || 0);
      indexDone = Boolean(resumeCkpt.indexDone);
      onProgress(
        indexDone ? 45 : Math.min(42, 5 + Math.floor(pageNum * 0.6)),
        `▶️ 已从断点恢复（已有 ${itemsByKey.size} 条，第 ${pageNum} 页）...`
      );
    } else {
      onProgress(5, `正在扫描云端图库 (${cleanAccount})...`);
    }

    const persistCkpt = async () => {
      await saveScanCheckpoint(signedInEmail, {
        account: cleanAccount,
        email: signedInEmail,
        pageId,
        pageNum,
        indexDone,
        seenPageIds: Array.from(seenPageIds),
        items: Array.from(itemsByKey.values()),
      });
    };

    let resumedFirstPage = Boolean(resumeCkpt && resumeCkpt.account === cleanAccount && !indexDone && pageId);
    while (!indexDone) {
      if (shouldAbort()) {
        await persistCkpt();
        const err = new Error(`已暂停扫描（已保存断点：${itemsByKey.size} 条，下次可直接继续）。`);
        err.isPausedCheckpoint = true;
        throw err;
      }
      pageNum += 1;
      let data;
      try {
        data = await photosRpc("lcxiM", [pageId, null, 500, null, 1, 3], 1, 2000);
        resumedFirstPage = false;
      } catch (rpcErr) {
        if (resumedFirstPage) {
          // Self-heal expired Google Photos pagination cursor: reset Phase 1 cursor while keeping IndexedDB detail cache!
          await clearScanCheckpoint(signedInEmail);
          itemsByKey.clear();
          seenPageIds.clear();
          pageId = null;
          pageNum = 0;
          resumedFirstPage = false;
          onProgress(5, "ℹ️ 上次断点分页游标已过期，保留本地详情缓存自动从第 1 页重扫...");
          continue;
        }
        throw rpcErr;
      }
      if (!Array.isArray(data)) throw new Error(`第 ${pageNum} 页返回异常。`);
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
      onProgress(Math.min(42, 5 + Math.floor(pageNum * 0.6)), `索引扫描：已发现 ${itemsByKey.size} 条（第 ${pageNum} 页）...`);
      const nextPage = data[1] || null;
      if (list.length === 0 && nextPage) throw new Error("扫描结果异常中断，拒绝截断。");
      if (!nextPage) {
        indexDone = true;
        pageId = null;
        await persistCkpt();
        break;
      }
      if (seenPageIds.has(nextPage)) throw new Error("检测到重复分页，已中止。");
      seenPageIds.add(nextPage);
      pageId = nextPage;
      if (pageNum % 5 === 0) {
        await persistCkpt();
      }
      await sleep(80);
    }

    // Apply local IndexedDB detail cache first -> only fetch EWgK9e for brand-new/uncached items!
    const allKeys = Array.from(itemsByKey.keys());
    const uncachedKeys = [];
    let cacheHits = 0;
    let enrichedCount = 0;
    for (const k of allKeys) {
      const target = itemsByKey.get(k);
      if (target.fileName != null && target.size != null) {
        enrichedCount += 1;
        continue;
      }
      const cached = enrichCache[k];
      if (!forceFull && cached && typeof cached.fileName === "string" && typeof cached.size === "number") {
        target.fileName = cached.fileName;
        target.size = cached.size;
        target.takesUpSpace = cached.takesUpSpace ?? null;
        target.spaceTaken = cached.spaceTaken ?? null;
        target.isOriginalQuality = cached.isOriginalQuality ?? null;
        cacheHits += 1;
        enrichedCount += 1;
      } else {
        uncachedKeys.push(k);
      }
    }

    onProgress(
      45,
      uncachedKeys.length === 0
        ? `⚡ 详情全部命中本地缓存 (${cacheHits}/${allKeys.length})，跳过拉取！`
        : `⚡ 命中本地缓存 ${cacheHits} 条，仅拉取新增 ${uncachedKeys.length} 条详情...`
    );

    const BATCH = 2000;
    const emptyFlags = [
      null, null, null, null, null, null, null, null, null, null, null, null,
      null, null, null, null, null, null, null, null, null, null, null, null,
      [], null, null, null, null, null, null, null, null, null, null, [],
    ];
    let cacheDirty = false;
    for (let i = 0; i < uncachedKeys.length; i += BATCH) {
      if (shouldAbort()) {
        if (cacheDirty) await saveEnrichCacheMap(signedInEmail, enrichCache);
        await persistCkpt();
        const err = new Error(`已暂停扫描（已保存断点：${enrichedCount}/${allKeys.length} 条，下次可直接继续）。`);
        err.isPausedCheckpoint = true;
        throw err;
      }
      const chunk = uncachedKeys.slice(i, i + BATCH);
      const req = [[[chunk.map((k) => [k])], [emptyFlags]]];
      const resp = await photosRpc("EWgK9e", req, 1, 2000);
      const details = resp?.[0]?.[1];
      if (!Array.isArray(details)) throw new Error("详情补齐返回异常，拒绝提交残缺清单。");
      for (const d of details) {
        const mk = d?.[0];
        const target = itemsByKey.get(mk);
        const meta = d?.[1];
        if (!target || !Array.isArray(meta)) continue;
        const quotaTail = meta?.at?.(-1);
        const fileName = typeof meta?.[3] === "string" && meta[3].trim() ? meta[3].trim() : null;
        const sizeVal = typeof meta?.[9] === "number" && Number.isFinite(meta[9]) && meta[9] >= 0 && meta[9] < 1e12 ? meta[9] : null;
        target.fileName = fileName;
        target.size = sizeVal;
        target.takesUpSpace = quotaTail?.[0] == null ? null : quotaTail[0] === 1;
        target.spaceTaken = quotaTail?.[1] ?? null;
        target.isOriginalQuality = quotaTail?.[2] === 2 ? true : quotaTail?.[2] === 1 ? false : null;
        if (fileName !== null && sizeVal !== null) {
          enrichedCount += 1;
          enrichCache[mk] = {
            fileName,
            size: sizeVal,
            takesUpSpace: target.takesUpSpace,
            spaceTaken: target.spaceTaken,
            isOriginalQuality: target.isOriginalQuality,
          };
          cacheDirty = true;
        }
      }
      const done = Math.min(i + BATCH, uncachedKeys.length);
      onProgress(
        45 + Math.round((done / Math.max(1, uncachedKeys.length)) * 42),
        `增量拉取详情：${done} / ${uncachedKeys.length}（缓存命中 ${cacheHits}）...`
      );
      await saveEnrichCacheMap(signedInEmail, enrichCache);
      await persistCkpt();
      cacheDirty = false;
      if (i + BATCH < uncachedKeys.length) await sleep(150);
    }

    if (allKeys.length > 0 && enrichedCount < allKeys.length * 0.95) {
      throw new Error(`详情补齐率偏低 (${enrichedCount}/${allKeys.length})，已中止防误判。`);
    }

    // Prune deleted mediaKeys from local enrichCache so browser cache stays lean over time
    if (allKeys.length > 0) {
      const liveSet = new Set(allKeys);
      let pruned = 0;
      for (const cachedKey of Object.keys(enrichCache)) {
        if (!liveSet.has(cachedKey)) {
          delete enrichCache[cachedKey];
          pruned += 1;
        }
      }
      if (pruned > 0 || cacheDirty) {
        await saveEnrichCacheMap(signedInEmail, enrichCache);
      }
    }
    await clearScanCheckpoint(signedInEmail);

    return {
      account: cleanAccount,
      google_email: signedInEmail,
      source_path: window.location.pathname,
      exported_at: new Date().toISOString(),
      total: itemsByKey.size,
      enriched: enrichedCount,
      cache_hits: cacheHits,
      fetched_new: uncachedKeys.length,
      items: Array.from(itemsByKey.values()),
    };
  }

  async function extractRecentCloudSlice(accountLabel, cutoffMs, onProgress, shouldAbort) {
    if (!isMainLibraryRoot()) {
      throw new Error(`请先点黄色按钮回到主图库首页 (${getUserPrefix() || ""}/) 再操作。`);
    }
    const signedInEmail = getSignedInEmail();
    if (!signedInEmail) throw new Error("未读取到当前登录邮箱，请刷新页面。");
    const cleanAccount = String(accountLabel || "").trim();
    if (!/^[A-Za-z0-9_-]+$/.test(cleanAccount)) throw new Error("当前邮箱未匹配到本地账号。");

    const enrichCache = await loadEnrichCacheMap(signedInEmail);
    const itemsByKey = new Map();
    const seenPageIds = new Set();
    let pageId = null;
    let pageNum = 0;
    let consecutiveOldPages = 0;
    let sliceCompleteUntilMs = null;
    const MAX_PAGES = 25;

    onProgress(8, "⚡ 正在快速扫描近一个月云端记录...");
    while (pageNum < MAX_PAGES) {
      if (shouldAbort()) throw new Error("已中止快速扫描。");
      pageNum += 1;
      const data = await photosRpc("lcxiM", [pageId, null, 500, null, 1, 3], 1, 2000);
      if (!Array.isArray(data)) throw new Error(`第 ${pageNum} 页返回异常。`);
      const list = Array.isArray(data[0]) ? data[0] : [];
      let pageHasRecent = false;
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
        const tsVal = raw?.[2] ?? null;
        const createdVal = raw?.[5] ?? null;
        if ((typeof tsVal === "number" && tsVal >= cutoffMs) || (typeof createdVal === "number" && createdVal >= cutoffMs)) {
          pageHasRecent = true;
        }
        itemsByKey.set(mediaKey, {
          mediaKey,
          timestamp: tsVal,
          timezoneOffset: raw?.[4] ?? null,
          creationTimestamp: createdVal,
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
      onProgress(Math.min(45, 10 + pageNum * 7), `⚡ 快速索引：已扫 ${itemsByKey.size} 条（第 ${pageNum} 页）...`);
      const nextPage = data[1] || null;
      if (!nextPage) {
        sliceCompleteUntilMs = 0;
        break;
      }
      if (!pageHasRecent && list.length > 0) {
        consecutiveOldPages += 1;
        if (consecutiveOldPages >= 2) {
          sliceCompleteUntilMs = cutoffMs;
          break;
        }
      } else {
        consecutiveOldPages = 0;
      }
      if (seenPageIds.has(nextPage)) break;
      seenPageIds.add(nextPage);
      pageId = nextPage;
      await sleep(60);
    }

    const allKeys = Array.from(itemsByKey.keys());
    const uncachedKeys = [];
    let cacheHits = 0;
    for (const k of allKeys) {
      const target = itemsByKey.get(k);
      const cached = enrichCache[k];
      if (cached && typeof cached.fileName === "string" && typeof cached.size === "number") {
        target.fileName = cached.fileName;
        target.size = cached.size;
        target.takesUpSpace = cached.takesUpSpace ?? null;
        target.spaceTaken = cached.spaceTaken ?? null;
        target.isOriginalQuality = cached.isOriginalQuality ?? null;
        cacheHits += 1;
      } else {
        uncachedKeys.push(k);
      }
    }

    const BATCH = 2000;
    const emptyFlags = [
      null, null, null, null, null, null, null, null, null, null, null, null,
      null, null, null, null, null, null, null, null, null, null, null, null,
      [], null, null, null, null, null, null, null, null, null, null, [],
    ];
    let cacheDirty = false;
    for (let i = 0; i < uncachedKeys.length; i += BATCH) {
      if (shouldAbort()) throw new Error("已中止快速扫描。");
      const chunk = uncachedKeys.slice(i, i + BATCH);
      const req = [[[chunk.map((k) => [k])], [emptyFlags]]];
      const resp = await photosRpc("EWgK9e", req, 1, 2000);
      const details = resp?.[0]?.[1];
      if (!Array.isArray(details)) throw new Error("快速扫描详情返回异常，已中止。");
      for (const d of details) {
        const mk = d?.[0];
        const target = itemsByKey.get(mk);
        const meta = d?.[1];
        if (!target || !Array.isArray(meta)) continue;
        const quotaTail = meta?.at?.(-1);
        const fileName = typeof meta?.[3] === "string" && meta[3].trim() ? meta[3].trim() : null;
        const sizeVal = typeof meta?.[9] === "number" && Number.isFinite(meta[9]) && meta[9] >= 0 && meta[9] < 1e12 ? meta[9] : null;
        target.fileName = fileName;
        target.size = sizeVal;
        target.takesUpSpace = quotaTail?.[0] == null ? null : quotaTail[0] === 1;
        target.spaceTaken = quotaTail?.[1] ?? null;
        target.isOriginalQuality = quotaTail?.[2] === 2 ? true : quotaTail?.[2] === 1 ? false : null;
        if (fileName !== null && sizeVal !== null) {
          enrichCache[mk] = {
            fileName,
            size: sizeVal,
            takesUpSpace: target.takesUpSpace,
            spaceTaken: target.spaceTaken,
            isOriginalQuality: target.isOriginalQuality,
          };
          cacheDirty = true;
        }
      }
      onProgress(
        50 + Math.round((Math.min(i + BATCH, uncachedKeys.length) / Math.max(1, uncachedKeys.length)) * 25),
        `⚡ 匹配文件名：新增详情 ${Math.min(i + BATCH, uncachedKeys.length)}/${uncachedKeys.length}（缓存命中 ${cacheHits}）...`
      );
    }
    if (cacheDirty) {
      await saveEnrichCacheMap(signedInEmail, enrichCache);
    }
    return {
      items: Array.from(itemsByKey.values()),
      sliceCompleteUntilMs,
      pageNum,
      cacheHits,
      fetchedNew: uncachedKeys.length,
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
      throw new Error(`请先回到主图库首页 (${getUserPrefix() || ""}/) 再操作。`);
    }
    const signedInEmail = getSignedInEmail();
    const info = validateCleanupPlan(plan, signedInEmail);
    if (info.total <= 0) {
      onProgress(100, "当前没有待清理项。");
      return false;
    }

    if (mode === "album") {
      const isReclaim = plan.plan_kind === "quota_reclaim";
      const isNasDel = plan.plan_kind === "nas_deletions";
      const kindDesc = isNasDel ? "近 30 天 NAS 已删" : isReclaim ? "洗配额" : "待删";
      if (!window.confirm(`账号：${signedInEmail} (${info.account})\n将 ${info.total} 项加入${kindDesc}复核相册（不会删除任何照片），继续？`)) {
        onProgress(0, "已取消。");
        return false;
      }
      const albumPrefix = isNasDel ? "PixelSync-NAS已删复核" : isReclaim ? "PixelSync-洗配额复核" : "PixelSync-待删复核";
      const albumName = `${albumPrefix}-${info.account}-${new Date().toISOString().slice(0, 10)}`;
      onProgress(10, `正在创建相册 "${albumName}"...`);
      const created = await photosRpc("OXvT9d", [albumName, null, 2], 1, 3000);
      const albumKey = created?.[0]?.[0];
      if (typeof albumKey !== "string" || !albumKey) throw new Error("创建待审相册失败。");
      const keys = plan.trash_media_keys;
      for (let i = 0; i < keys.length; i += 200) {
        if (shouldAbort()) throw new Error("已中止。");
        const batch = keys.slice(i, i + 200);
        const res = await photosRpc("E1Cajb", [batch, albumKey], 1, 3000);
        if (!Array.isArray(res) || res.length === 0) throw new Error("加入相册返回异常，已中止。");
        const done = Math.min(i + 200, keys.length);
        onProgress(15 + Math.round((done / keys.length) * 85), `加入复核相册：${done} / ${keys.length}`);
        await sleep(1000);
      }
      onProgress(100, `✅ 已建相册 "${albumName}"（${keys.length} 项，未删除）。抽查无误后即可移入回收站。`);
      return true;
    }

    if (mode === "trash" || mode === "restore") {
      const keys = plan.trash_dedup_keys;
      const isReclaim = plan.plan_kind === "quota_reclaim";
      const isNasDel = plan.plan_kind === "nas_deletions";
      const label = mode === "trash" ? "移入 60 天回收站" : "从回收站还原";
      const extraHint =
        mode === "trash"
          ? isNasDel
            ? `\n（均已精确核验为近 ${plan.window_days || 30} 天内经群晖上传且 NAS 已删的照片；移入 60 天回收站，随时可点下方撤销还原）`
            : isReclaim
              ? `\n（均已核验 NAS 只读原片字节存在；旧占空间云端副本进 60 天回收站后，将自动通知群晖排入 Pixel 1 重传免空间原画质版，释放约 ${info.reclaimSize}）`
              : "\n（进入回收站保留 60 天，随时可点下方撤销还原）"
          : "";
      if (
        !window.confirm(
          `账号核对：${signedInEmail} (${info.account})\n确认对这 ${keys.length} 项执行【${label}】？${extraHint}`
        )
      ) {
        onProgress(0, "已取消。");
        return false;
      }
      for (let i = 0; i < keys.length; i += 100) {
        if (shouldAbort()) {
          const err = new Error(`已中止（已处理前 ${i} 项）。`);
          err.processedCount = i;
          throw err;
        }
        const batch = keys.slice(i, i + 100);
        const req = mode === "trash" ? [null, 1, batch, 3] : [null, 3, batch, 2];
        const res = await photosRpc("XwAOJf", req, 1, 3000);
        if (!Array.isArray(res) || res.length === 0) {
          const err = new Error(`${label}返回异常，已中止（已处理前 ${i} 项）。`);
          err.processedCount = i;
          throw err;
        }
        const done = Math.min(i + 100, keys.length);
        onProgress(Math.round((done / keys.length) * 100), `${label}：${done} / ${keys.length}`);
        await sleep(1500);
      }
      onProgress(100, `✅ 全部 ${keys.length} 项已完成【${label}】！`);
      return true;
    }
    return false;
  }

  // ===== Ultra-Simple 2-Step Floating UI =====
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
      width: "360px",
      maxHeight: "84vh",
      overflowY: "auto",
      background: "#202124",
      border: "1px solid #3c4043",
      borderRadius: "12px",
      padding: "14px",
      boxShadow: "0 10px 34px rgba(0,0,0,0.55)",
    });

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

    function mkBtn(text, bg) {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = text;
      Object.assign(b.style, {
        width: "100%",
        padding: "9px 12px",
        borderRadius: "8px",
        border: "none",
        background: bg,
        color: "#fff",
        fontWeight: "600",
        cursor: "pointer",
        marginBottom: "6px",
        fontSize: "13px",
      });
      return b;
    }

    function mkLinkBtn(text, color = "#8ab4f8") {
      const b = document.createElement("button");
      b.type = "button";
      b.textContent = text;
      Object.assign(b.style, {
        background: "transparent",
        border: "none",
        color,
        fontSize: "12px",
        cursor: "pointer",
        padding: "3px 0",
        textDecoration: "underline",
        textAlign: "left",
      });
      return b;
    }

    function setBtnEnabled(btn, enabled) {
      btn.disabled = !enabled;
      btn.style.opacity = enabled ? "1" : "0.4";
      btn.style.cursor = enabled ? "pointer" : "not-allowed";
    }

    // Header
    const header = document.createElement("div");
    Object.assign(header.style, { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "10px" });
    const title = document.createElement("div");
    title.textContent = "Pixel Photo Sync";
    title.style.fontWeight = "700";
    title.style.fontSize = "14px";
    const hdrActions = document.createElement("div");
    Object.assign(hdrActions.style, { display: "flex", gap: "8px" });
    const refreshBtn = mkIconBtn("↻", "刷新群晖状态");
    const settingsBtn = mkIconBtn("⚙️", "群晖 API 设置");
    const closeBtn = mkIconBtn("✕", "收起");
    hdrActions.append(refreshBtn, settingsBtn, closeBtn);
    header.append(title, hdrActions);

    // Settings drawer
    const settingsBox = document.createElement("div");
    Object.assign(settingsBox.style, { display: "none", background: "#2d2e31", borderRadius: "8px", padding: "10px", marginBottom: "10px" });
    const urlInput = document.createElement("input");
    urlInput.type = "text";
    urlInput.value = apiUrl;
    urlInput.placeholder = "NAS API 地址 (如 http://192.0.2.10:8765)";
    const tokenInput = document.createElement("input");
    tokenInput.type = "password";
    tokenInput.value = apiToken;
    tokenInput.placeholder = "共享 API Token（免 Token 模式留空）";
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
    const saveCfgBtn = mkBtn("保存设置（多账号共用）", "#1a73e8");
    saveCfgBtn.style.marginBottom = "0";
    settingsBox.append(urlInput, tokenInput, saveCfgBtn);

    // Compact status card
    const statusCard = document.createElement("div");
    Object.assign(statusCard.style, {
      background: "#2d2e31",
      borderRadius: "8px",
      padding: "9px 10px",
      marginBottom: "10px",
      lineHeight: "1.5",
      fontSize: "12px",
      whiteSpace: "pre-wrap",
      wordBreak: "break-word",
    });

    const jumpBtn = mkBtn("先回到当前账号主图库首页", "#3b3214");
    jumpBtn.style.display = "none";
    jumpBtn.style.color = "#fde293";
    jumpBtn.style.border = "1px solid #fbbc04";
    jumpBtn.addEventListener("click", () => {
      window.location.href = `${getUserPrefix() || ""}/`;
    });

    // === NAS DELETION SYNC AREA (Recent 30d pixel-uploaded only, 5-second fast scan!) ===
    const nasDelArea = document.createElement("div");
    Object.assign(nasDelArea.style, {
      display: "none",
      background: "#312322",
      border: "1px solid #c55a4b",
      borderRadius: "8px",
      padding: "9px 10px",
      marginBottom: "8px",
    });
    const nasDelInfo = document.createElement("div");
    Object.assign(nasDelInfo.style, {
      fontSize: "12px",
      lineHeight: "1.45",
      color: "#fad2cf",
      whiteSpace: "pre-wrap",
      marginBottom: "7px",
    });
    const nasDelTrashBtn = mkBtn("🗑️ 5秒秒扫移入 60 天回收站", "#c5221f");
    const nasDelLinkRow = document.createElement("div");
    Object.assign(nasDelLinkRow.style, { display: "flex", justifyContent: "space-between", alignItems: "center", gap: "8px", flexWrap: "wrap" });
    const nasDelAlbumLink = mkLinkBtn("先建复核相册（不删照片）", "#f6aea9");
    const nasDelArchiveGoneLink = mkLinkBtn("归档已不在云端项", "#fde293");
    nasDelArchiveGoneLink.style.display = "none";
    const nasDelOpenTrashLink = mkLinkBtn("打开回收站查看", "#8ab4f8");
    nasDelOpenTrashLink.style.display = "none";
    nasDelOpenTrashLink.addEventListener("click", () => {
      window.open(`${getUserPrefix() || ""}/trash`, "_blank");
    });
    nasDelLinkRow.append(nasDelAlbumLink, nasDelArchiveGoneLink, nasDelOpenTrashLink);
    nasDelArea.append(nasDelInfo, nasDelTrashBtn, nasDelLinkRow);

    // === MAIN BUTTON 1: One-click Incremental / Resumable Scan ===
    const scanSyncBtn = mkBtn("① 增量扫描同步（缓存提速 + 支持断点续扫）", "#1a73e8");
    const discardCkptLink = mkLinkBtn("清除断点，从头重扫", "#9aa0a6");
    discardCkptLink.style.display = "none";
    discardCkptLink.style.marginBottom = "6px";

    const resultCard = document.createElement("div");
    Object.assign(resultCard.style, {
      display: "none",
      background: "#2d2e31",
      borderRadius: "8px",
      padding: "9px 10px",
      marginBottom: "8px",
      fontSize: "12px",
      lineHeight: "1.5",
      whiteSpace: "pre-wrap",
      maxHeight: "155px",
      overflowY: "auto",
    });

    // === MAIN BUTTON 2: Guided Cleanup Action (adapts automatically!) ===
    const cleanupArea = document.createElement("div");
    cleanupArea.style.display = "none";
    const primaryCleanBtn = mkBtn("② 生成复核相册（不删照片）", "#188038");
    const secondaryLinkRow = document.createElement("div");
    Object.assign(secondaryLinkRow.style, { display: "flex", justifyContent: "space-between", alignItems: "center", marginBottom: "6px" });
    const directTrashLink = mkLinkBtn("跳过相册，直接移入回收站", "#f28b82");
    const openTrashLink = mkLinkBtn("打开回收站查看", "#8ab4f8");
    openTrashLink.style.display = "none";
    openTrashLink.addEventListener("click", () => {
      window.open(`${getUserPrefix() || ""}/trash`, "_blank");
    });
    secondaryLinkRow.append(directTrashLink, openTrashLink);
    cleanupArea.append(primaryCleanBtn, secondaryLinkRow);

    // === QUOTA RECLAIM AREA (1A: NAS-verified pre-Pixel quota reclaim) ===
    const reclaimArea = document.createElement("div");
    Object.assign(reclaimArea.style, {
      display: "none",
      background: "#2a2233",
      border: "1px solid #6a3d9a",
      borderRadius: "8px",
      padding: "9px 10px",
      marginBottom: "8px",
    });
    const reclaimInfo = document.createElement("div");
    Object.assign(reclaimInfo.style, {
      fontSize: "12px",
      lineHeight: "1.45",
      color: "#e9d5ff",
      whiteSpace: "pre-wrap",
      marginBottom: "7px",
    });
    const reclaimTrashBtn = mkBtn("♻️ 一键洗配额：删旧占空间并排 Pixel 重传", "#7b1fa2");
    const reclaimLinkRow = document.createElement("div");
    Object.assign(reclaimLinkRow.style, { display: "flex", justifyContent: "space-between", alignItems: "center" });
    const reclaimAlbumLink = mkLinkBtn("先建洗配额复核相册（不删照片）", "#d7aefb");
    const reclaimOpenTrashLink = mkLinkBtn("打开回收站查看", "#8ab4f8");
    reclaimOpenTrashLink.style.display = "none";
    reclaimOpenTrashLink.addEventListener("click", () => {
      window.open(`${getUserPrefix() || ""}/trash`, "_blank");
    });
    reclaimLinkRow.append(reclaimAlbumLink, reclaimOpenTrashLink);
    reclaimArea.append(reclaimInfo, reclaimTrashBtn, reclaimLinkRow);

    // Undo bar (persisted across reloads for last trashed batch!)
    const undoBtn = mkLinkBtn("", "#fde293");
    undoBtn.style.display = "none";
    undoBtn.style.marginBottom = "6px";

    // Progress + Abort + Log
    const barBg = document.createElement("div");
    Object.assign(barBg.style, { height: "5px", borderRadius: "999px", background: "#3c4043", overflow: "hidden", marginTop: "6px", marginBottom: "6px" });
    const barFill = document.createElement("div");
    Object.assign(barFill.style, { width: "0%", height: "100%", background: "#8ab4f8", transition: "width 0.2s ease" });
    barBg.appendChild(barFill);

    const abortBtn = mkBtn("⏸️ 暂停并保存断点", "#ea8600");
    abortBtn.style.display = "none";

    const logBox = document.createElement("div");
    Object.assign(logBox.style, {
      background: "#171717",
      borderRadius: "6px",
      padding: "7px 8px",
      fontSize: "11.5px",
      lineHeight: "1.45",
      maxHeight: "96px",
      overflowY: "auto",
      color: "#bdc1c6",
      whiteSpace: "pre-wrap",
      wordBreak: "break-word",
    });
    logBox.textContent = "就绪。点上方蓝色按钮即可自动扫描最新状态。";

    // Collapsible Advanced / Offline Drawer (kept out of the way!)
    const advDetails = document.createElement("details");
    Object.assign(advDetails.style, { marginTop: "10px", borderTop: "1px solid #3c4043", paddingTop: "8px" });
    const advSummary = document.createElement("summary");
    advSummary.textContent = "高级 / 离线选项";
    Object.assign(advSummary.style, { fontSize: "11.5px", color: "#9aa0a6", cursor: "pointer" });
    const advBody = document.createElement("div");
    advBody.style.marginTop = "8px";

    const skipQuotaLabel = document.createElement("label");
    Object.assign(skipQuotaLabel.style, { display: "flex", alignItems: "center", gap: "6px", marginBottom: "8px", fontSize: "11.5px", color: "#bdc1c6", cursor: "pointer" });
    const skipQuotaChk = document.createElement("input");
    skipQuotaChk.type = "checkbox";
    skipQuotaLabel.append(skipQuotaChk, document.createTextNode("同时跳过「占空间」旧照（默认不勾：保留经 Pixel 洗白）"));

    const cachedPlanBtn = mkBtn("重新读取群晖缓存计划（零扫描）", "#3c4043");
    cachedPlanBtn.style.fontSize = "12px";
    const forceFullBtn = mkBtn("强制全量重扫（清空本地详情缓存）", "#5f3b3b");
    forceFullBtn.style.fontSize = "12px";
    const dlOnlyBtn = mkBtn("仅下载本地 .json 备份", "#3c4043");
    dlOnlyBtn.style.fontSize = "12px";
    const fileInput = document.createElement("input");
    fileInput.type = "file";
    fileInput.accept = ".json,application/json";
    Object.assign(fileInput.style, { width: "100%", marginTop: "4px", color: "#bdc1c6", fontSize: "11.5px" });
    advBody.append(skipQuotaLabel, cachedPlanBtn, forceFullBtn, dlOnlyBtn, fileInput);
    advDetails.append(advSummary, advBody);

    panel.append(header, settingsBox, statusCard, jumpBtn, nasDelArea, scanSyncBtn, discardCkptLink, resultCard, cleanupArea, reclaimArea, undoBtn, barBg, abortBtn, logBox, advDetails);
    root.append(toggleBtn, panel);
    document.body.appendChild(root);

    let busy = false;
    let abortFlag = false;
    let apiOnline = false;
    let matchedAccount = null;
    let activePlan = null;
    let activeReclaimPlan = null;
    let activeNasDelGoneIds = [];
    let pendingCheckpoint = null;
    let autoLoadedAccount = "";
    let albumCreatedForActivePlan = false;
    let lastTrashedPlan = null;

    function setLog(msg, isErr = false) {
      logBox.style.color = isErr ? "#f28b82" : "#bdc1c6";
      logBox.textContent = msg;
      console[isErr ? "error" : "log"]("[pixel-sync]", msg);
    }

    function setProgress(pct, msg) {
      barFill.style.width = `${Math.max(0, Math.min(100, pct))}%`;
      setLog(msg, false);
    }

    async function loadSavedUndo(accountName) {
      lastTrashedPlan = null;
      undoBtn.style.display = "none";
      if (!accountName) return;
      try {
        const raw = await gmGet(KEY_LAST_TRASHED_PREFIX + accountName, "");
        if (!raw) return;
        const parsed = JSON.parse(raw);
        const info = validateCleanupPlan(parsed, getSignedInEmail());
        if (info.total > 0) {
          lastTrashedPlan = parsed;
          undoBtn.textContent = `↩️ 撤销：还原上次移入回收站的 ${info.total} 项`;
          undoBtn.style.display = "block";
        }
      } catch (_) {
        // expired or mismatched
      }
    }

    function renderActivePlan(planObj, headerPrefix = "") {
      const info = validateCleanupPlan(planObj, getSignedInEmail());
      albumCreatedForActivePlan = false;
      const r = info.byReason || {};
      const lines = [];
      if (headerPrefix) lines.push(headerPrefix);
      if (info.total <= 0) {
        activePlan = null;
        lines.push(`✨ 云端很干净：当前 0 项待清理重复/旧静态图（人工复核池 ${info.manualReview} 项）。`);
        resultCard.style.display = "block";
        resultCard.style.color = "#81c995";
        resultCard.textContent = lines.join("\n");
        cleanupArea.style.display = "none";
        updateButtons();
        return;
      }
      activePlan = planObj;
      lines.push(
        `🧹 发现 ${info.total} 项可安全清理（${info.trashSize}，释放配额 ${info.reclaimSize}）\n` +
        `Live替静态 ${r.replace_static_with_live || 0} | 碎片MOV ${r.orphan_live_mov || 0} | 洗配额 ${r.reclaim_quota_dup || 0} | 精确重复 ${r.early_exact_dup || 0}`
      );
      const samples = (planObj.actions || []).slice(0, 6);
      if (samples.length) {
        lines.push("抽查（保留 ← 删旧）：");
        for (const a of samples) {
          lines.push(`• ${a.keep?.fileName || "?"} ← ${a.trash?.fileName || "?"}`);
        }
      }
      resultCard.style.display = "block";
      resultCard.style.color = "#fde293";
      resultCard.textContent = lines.join("\n");
      cleanupArea.style.display = "block";
      openTrashLink.style.display = "none";
      updateButtons();
    }

    function renderReclaimPlan(reclaimPlanObj) {
      if (!reclaimPlanObj || Number(reclaimPlanObj?.summary?.total_to_trash || 0) <= 0) {
        activeReclaimPlan = null;
        reclaimArea.style.display = "none";
        updateButtons();
        return;
      }
      const info = validateCleanupPlan(reclaimPlanObj, getSignedInEmail());
      activeReclaimPlan = reclaimPlanObj;
      const sum = reclaimPlanObj.summary || {};
      reclaimInfo.textContent =
        `♻️ 发现 ${info.total} 项「占空间」旧原图可洗配额（可省 ${info.reclaimSize}）\n` +
        `已 100% 核验 NAS 原片字节存在（已推去重 ${sum.already_pushed_sha1_deduped || 0} | 待传同哈希 ${sum.pending_will_sha1_dedup || 0}）。\n` +
        `点下方按钮将旧副本移入 60 天回收站，并自动排入 Pixel 1 重传免空间原画质版。`;
      reclaimTrashBtn.textContent = `♻️ 一键洗配额（${info.total} 项 · 省 ${info.reclaimSize}）`;
      reclaimTrashBtn.style.display = "block";
      reclaimAlbumLink.style.display = "inline-block";
      reclaimOpenTrashLink.style.display = "none";
      reclaimArea.style.display = "block";
      updateButtons();
    }

    function renderNasDelStatus(acc) {
      const cnt = Number(acc?.nas_deleted_pending_count || 0);
      const bytes = Number(acc?.nas_deleted_pending_bytes || 0);
      const wDays = Number(acc?.nas_deleted_window_days || 30);
      const errMsg = String(acc?.nas_deleted_error || "");
      activeNasDelGoneIds = [];
      nasDelArchiveGoneLink.style.display = "none";
      nasDelOpenTrashLink.style.display = "none";
      if (errMsg) {
        nasDelArea.style.display = "block";
        nasDelInfo.style.color = "#fde293";
        nasDelInfo.textContent = `⚠️ 近 ${wDays} 天 NAS 已删检测已保护熔断：${errMsg}`;
        nasDelTrashBtn.style.display = "none";
        nasDelAlbumLink.style.display = "none";
        return;
      }
      if (cnt <= 0) {
        nasDelArea.style.display = "none";
        return;
      }
      nasDelArea.style.display = "block";
      nasDelInfo.style.color = "#fad2cf";
      nasDelInfo.textContent =
        `🗑️ 近 ${wDays} 天 NAS 已删同步（仅限本系统上传）\n` +
        `检测到 ${cnt} 项（${fmtSize(bytes)}）已从群晖删除，点下方按钮约 5 秒快速匹配并移入 60 天回收站。`;
      nasDelTrashBtn.textContent = `🗑️ 5秒秒扫移入 60 天回收站（${cnt} 项）`;
      nasDelTrashBtn.style.display = "block";
      nasDelAlbumLink.style.display = "inline-block";
    }

    function updateButtons() {
      const canApi = !busy && apiOnline && Boolean(matchedAccount);
      const hasNasDel = Number(matchedAccount?.nas_deleted_pending_count || 0) > 0;
      setBtnEnabled(nasDelTrashBtn, canApi && hasNasDel);
      nasDelAlbumLink.disabled = !canApi || !hasNasDel;
      nasDelArchiveGoneLink.disabled = !canApi || activeNasDelGoneIds.length === 0;
      setBtnEnabled(scanSyncBtn, canApi);
      setBtnEnabled(cachedPlanBtn, canApi);
      setBtnEnabled(forceFullBtn, canApi);
      setBtnEnabled(dlOnlyBtn, !busy);

      if (pendingCheckpoint && matchedAccount && pendingCheckpoint.account === matchedAccount.name) {
        const cnt = (pendingCheckpoint.items || []).length;
        scanSyncBtn.textContent = `▶️ 继续上次扫描（已存断点 ${cnt} 条）`;
        scanSyncBtn.style.background = "#e37400";
        discardCkptLink.style.display = "inline-block";
        discardCkptLink.disabled = busy;
      } else {
        scanSyncBtn.textContent = "① 增量扫描同步（缓存提速 + 断点续扫）";
        scanSyncBtn.style.background = "#1a73e8";
        discardCkptLink.style.display = "none";
      }

      const hasPlan = Boolean(activePlan) && Number(activePlan?.summary?.total_to_trash || 0) > 0;
      if (hasPlan) {
        const n = activePlan.summary.total_to_trash;
        if (!albumCreatedForActivePlan) {
          primaryCleanBtn.textContent = `② 生成复核相册（${n} 项，不删照片）`;
          primaryCleanBtn.style.background = "#188038";
          directTrashLink.style.display = "inline-block";
        } else {
          primaryCleanBtn.textContent = `③ 确认移入 60 天回收站（${n} 项，可还原）`;
          primaryCleanBtn.style.background = "#d93025";
          directTrashLink.style.display = "none";
        }
        setBtnEnabled(primaryCleanBtn, !busy);
        directTrashLink.disabled = busy;
      } else {
        setBtnEnabled(primaryCleanBtn, false);
      }

      const hasReclaim = Boolean(activeReclaimPlan) && Number(activeReclaimPlan?.summary?.total_to_trash || 0) > 0;
      setBtnEnabled(reclaimTrashBtn, hasReclaim && canApi);
      reclaimAlbumLink.disabled = busy || !hasReclaim;
      undoBtn.disabled = busy;
    }

    async function refreshStatus() {
      const email = getSignedInEmail();
      const prefix = getUserPrefix() || "/";
      jumpBtn.style.display = isMainLibraryRoot() ? "none" : "block";
      matchedAccount = null;
      apiOnline = false;

      if (!email) {
        statusCard.style.color = "#f28b82";
        statusCard.textContent = `⚠️ 未检测到 Google Photos 登录态 (${prefix})，请刷新页面。`;
        updateButtons();
        return;
      }

      statusCard.style.color = "#bdc1c6";
      statusCard.textContent = `当前账号：${email} (${prefix})\n正在连接群晖...`;
      try {
        const st = await apiCall(apiUrl, apiToken, "GET", "/api/v1/status?with_device=1", null, 15000);
        apiOnline = true;
        const acc = (st.accounts || []).find((a) => String(a.google_email || "").toLowerCase() === email.toLowerCase()) || null;
        matchedAccount = acc;
        if (!acc) {
          statusCard.style.color = "#f28b82";
          statusCard.textContent = `⚠️ 当前邮箱 ${email} 未在群晖 profiles.json 中配置，已拦截防串号。`;
          updateButtons();
          return;
        }
        const dev = st.device || {};
        const ab = st.active_batch;
        const devLine =
          dev.state === "ready"
            ? `Pixel XL：剩 ${dev.free_mb}MB | ${dev.battery_level}% (${Number(dev.battery_temp_c || 0).toFixed(1)}°C)`
            : `Pixel XL：${dev.state || "未知"}`;
        const poolLine = ab ? `池子 [${ab.account}]：${ab.item_count}项 / ${fmtSize(ab.total_bytes)}` : "池子空闲";
        statusCard.style.color = "#e8eaed";
        const invDateShort = acc.latest_inventory_exported_at ? acc.latest_inventory_exported_at.slice(0, 16).replace("T", " ") + " UTC" : "尚未上传";
        statusCard.textContent =
          `✅ ${acc.name} ↔ ${email} (${prefix})\n` +
          `待传 ${fmtSize(acc.pending_bytes)} (${acc.pending_count}) | 已备 ${fmtSize(acc.backed_up_bytes)} | 已跳过 ${fmtSize(acc.skipped_cloud_bytes)}\n` +
          `${poolLine} | ${devLine}\n` +
          `群晖清单：${invDateShort}`;
        renderNasDelStatus(acc);
        await loadSavedUndo(acc.name);
        pendingCheckpoint = await loadScanCheckpoint(email);

        // Auto-load fresh cached plans from Synology on panel open -> ZERO scanning needed to clean or reclaim quota!
        if (acc.latest_inventory_exported_at && autoLoadedAccount !== acc.name && !activePlan && !activeReclaimPlan) {
          const invAgeDays = (Date.now() - Date.parse(acc.latest_inventory_exported_at)) / (86400 * 1000);
          if (Number.isFinite(invAgeDays) && invAgeDays >= -0.5 && invAgeDays <= 7.0) {
            autoLoadedAccount = acc.name;
            try {
              const resp = await apiCall(
                apiUrl,
                apiToken,
                "POST",
                "/api/v1/plan-cleanup",
                { account: acc.name, google_email: email },
                30000
              );
              primaryCleanBtn.style.display = "block";
              renderActivePlan(resp.plan, "⚡ 已免扫描自动加载群晖最新计划（无需重扫即可直接清理/洗配额）：");
              renderReclaimPlan(resp.reclaim_plan || null);
              setLog(
                `⚡ 已加载群晖缓存计划（待清理 ${resp.summary?.total_to_trash || 0} 项 | 洗配额 ${resp.reclaim_summary?.total_to_trash || 0} 项），可直接操作无需重扫。`
              );
            } catch (_) {
              // ignore silent auto-load error
            }
          }
        }
      } catch (err) {
        statusCard.style.color = "#fde293";
        statusCard.textContent = `当前账号：${email} (${prefix})\n⚠️ 无法连接群晖：${err?.message || err}\n请点右上角 ⚙️ 检查地址与 Token。`;
      }
      updateButtons();
    }

    async function runGuarded(fn) {
      if (busy) return;
      busy = true;
      abortFlag = false;
      abortBtn.style.display = "block";
      updateButtons();
      try {
        await fn();
      } catch (err) {
        if (err?.isPausedCheckpoint) {
          pendingCheckpoint = await loadScanCheckpoint(getSignedInEmail());
          setLog(`⏸️ ${err.message}`, false);
        } else {
          setLog(`❌ ${err?.message || err}`, true);
        }
      } finally {
        busy = false;
        abortBtn.style.display = "none";
        updateButtons();
      }
    }

    async function pruneServerInventoryQuietly(accName, mediaKeys) {
      if (!accName || !Array.isArray(mediaKeys) || mediaKeys.length === 0) return;
      try {
        await apiCall(
          apiUrl,
          apiToken,
          "POST",
          "/api/v1/inventory-prune",
          {
            account: accName,
            google_email: getSignedInEmail(),
            media_keys: mediaKeys,
          },
          60000
        );
      } catch (err) {
        console.warn("[pixel-sync] server inventory prune skipped:", err);
      }
    }

    async function executeTrashFlow(planObj) {
      let ok = false;
      let partialCount = 0;
      try {
        ok = await runCleanup(planObj, "trash", setProgress, () => abortFlag);
      } catch (err) {
        partialCount = Number(err?.processedCount || 0);
        const accName = planObj.account || matchedAccount?.name || "";
        if (partialCount > 0 && accName) {
          await pruneServerInventoryQuietly(accName, (planObj.trash_media_keys || []).slice(0, partialCount));
        }
        throw err;
      }
      if (!ok) return;
      const n = planObj.summary?.total_to_trash || 0;
      const accName = planObj.account || matchedAccount?.name || "";
      if (accName) {
        await gmSet(KEY_LAST_TRASHED_PREFIX + accName, JSON.stringify(planObj));
        await loadSavedUndo(accName);
        await pruneServerInventoryQuietly(accName, planObj.trash_media_keys || []);
      }
      // Clear active plan immediately so user never accidentally sees stale count or re-runs on same batch!
      activePlan = null;
      albumCreatedForActivePlan = false;
      resultCard.style.display = "block";
      resultCard.style.color = "#81c995";
      resultCard.textContent =
        `✅ 已将这 ${n} 项移入 Google Photos 60 天回收站，并已同步修剪群晖缓存清单（无需重扫）！\n` +
        `• 想确认效果：点下方「打开回收站查看」`;
      cleanupArea.style.display = "block";
      primaryCleanBtn.style.display = "none";
      directTrashLink.style.display = "none";
      openTrashLink.style.display = "inline-block";
      updateButtons();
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
      setLog("已保存设置（所有 Google 账号共用）。");
      await refreshStatus();
    });
    abortBtn.addEventListener("click", () => {
      abortFlag = true;
      setLog("正在停止...");
    });

    async function doScanAndSync(forceFull = false) {
      if (!matchedAccount) return;
      primaryCleanBtn.style.display = "block";
      const payload = await extractCloudInventory(
        matchedAccount.name,
        setProgress,
        () => abortFlag,
        { forceFull, resumeCheckpoint: forceFull ? null : pendingCheckpoint }
      );
      pendingCheckpoint = null;
      setProgress(
        90,
        `扫描完成 (${payload.total} 条，缓存命中 ${payload.cache_hits || 0} / 新拉 ${payload.fetched_new || 0})，正在同步群晖...`
      );
      const skipQ = skipQuotaChk.checked ? "1" : "0";
      const resp = await apiCall(
        apiUrl,
        apiToken,
        "POST",
        `/api/v1/inventory?apply=1&with_plan=1&skip_quota_consuming=${skipQ}`,
        payload,
        600000
      );
      const imp = resp.import_result || {};
      const impLine =
        `✅ 跳过已更新：自动跳过 ${imp.total_skipped || 0} 项（省 ${fmtSize(imp.saved_bytes)}）` +
        ` | 留待升Live ${imp.keep_to_replace_static || 0} | 洗配额 ${imp.keep_to_reclaim_quota || 0}`;
      if (resp.plan) {
        renderActivePlan(resp.plan, impLine);
      } else {
        resultCard.style.display = "block";
        resultCard.style.color = "#81c995";
        resultCard.textContent = impLine;
      }
      renderReclaimPlan(resp.reclaim_plan || null);
      setProgress(100, `✅ 增量同步完成（缓存命中 ${payload.cache_hits || 0} 条，仅新拉 ${payload.fetched_new || 0} 条详情）！`);
      await refreshStatus();
    }

    async function runNasDeletionFlow(mode) {
      if (!matchedAccount) return;
      const email = getSignedInEmail();
      const accName = matchedAccount.name;
      setProgress(5, "正在向群晖核验近 30 天 NAS 已删列表...");
      const candResp = await apiCall(apiUrl, apiToken, "POST", "/api/v1/nas-deletions-candidates", {
        account: accName,
        google_email: email,
      });
      const cands = candResp.candidates || [];
      if (cands.length === 0) {
        setProgress(100, "✨ 近 30 天内已无待同步清理的 NAS 已删照片。");
        await refreshStatus();
        return;
      }
      const wDays = Number(candResp.window_days || 30);
      const minMtimeMs = Number(candResp.min_mtime_ms || Date.now() - wDays * 86400 * 1000);
      const cutoffMs = Math.min(minMtimeMs, Date.now() - (wDays + 2) * 86400 * 1000) - 5 * 86400 * 1000;

      const slice = await extractRecentCloudSlice(accName, cutoffMs, setProgress, () => abortFlag);
      setProgress(80, `已快速扫描近一个月 ${slice.items.length} 条（${slice.pageNum} 页），正在精确匹配哈希文件名...`);
      const planResp = await apiCall(
        apiUrl,
        apiToken,
        "POST",
        "/api/v1/plan-nas-deletions",
        {
          account: accName,
          google_email: email,
          items: slice.items,
          slice_complete_until_ms: slice.sliceCompleteUntilMs,
        },
        120000
      );
      const planObj = planResp.plan;
      const sum = planObj?.summary || {};
      const totalToTrash = Number(sum.total_to_trash || 0);
      const goneIds = Array.isArray(planObj?.already_gone_item_ids) ? planObj.already_gone_item_ids : [];
      activeNasDelGoneIds = goneIds;

      if (totalToTrash <= 0) {
        if (goneIds.length > 0) {
          nasDelInfo.style.color = "#fde293";
          nasDelInfo.textContent =
            `ℹ️ 这 ${goneIds.length} 项在 Google Photos 云端已不存在（可能已在手机/网页端手动删除）。\n` +
            `点下方「归档已不在云端项」即可清除提示。`;
          nasDelArchiveGoneLink.textContent = `归档已不在云端项（${goneIds.length} 项）`;
          nasDelArchiveGoneLink.style.display = "inline-block";
          setProgress(100, `扫描完成：云端匹配 0 项，${goneIds.length} 项已不在云端。`);
        } else {
          setProgress(100, `扫描完成（共扫 ${slice.items.length} 条）：未匹配到可安全移入回收站的云端副本（待核 ${sum.not_found_in_slice || 0} 项）。`);
        }
        updateButtons();
        return;
      }

      if (mode === "album") {
        await runCleanup(planObj, "album", setProgress, () => abortFlag);
        return;
      }

      let ok = false;
      try {
        ok = await runCleanup(planObj, "trash", setProgress, () => abortFlag);
      } catch (err) {
        const partialCount = Number(err?.processedCount || 0);
        if (partialCount > 0) {
          const partialMediaKeys = (planObj.trash_media_keys || []).slice(0, partialCount);
          const partialItemIds = Array.from(
            new Set(
              (planObj.actions || [])
                .slice(0, partialCount)
                .map((a) => Number(a?.nas_item_id || 0))
                .filter((id) => id > 0)
            )
          );
          await pruneServerInventoryQuietly(accName, partialMediaKeys);
          if (partialItemIds.length > 0) {
            try {
              await apiCall(apiUrl, apiToken, "POST", "/api/v1/nas-deletions-ack", {
                account: accName,
                google_email: email,
                item_ids: partialItemIds,
              });
            } catch (_) {
              // best-effort partial ack
            }
          }
        }
        throw err;
      }
      if (!ok) return;

      await gmSet(KEY_LAST_TRASHED_PREFIX + accName, JSON.stringify(planObj));
      await loadSavedUndo(accName);
      await pruneServerInventoryQuietly(accName, planObj.trash_media_keys || []);
      const ackIds = Array.from(new Set([...(planObj.ack_item_ids || []), ...goneIds]));
      await apiCall(apiUrl, apiToken, "POST", "/api/v1/nas-deletions-ack", {
        account: accName,
        google_email: email,
        item_ids: ackIds,
      });
      activeNasDelGoneIds = [];
      nasDelArchiveGoneLink.style.display = "none";
      nasDelTrashBtn.style.display = "none";
      nasDelAlbumLink.style.display = "none";
      nasDelOpenTrashLink.style.display = "inline-block";
      nasDelInfo.style.color = "#81c995";
      nasDelInfo.textContent =
        `✅ 已将 ${totalToTrash} 项近 ${wDays} 天 NAS 已删照片移入 Google Photos 60 天回收站` +
        (goneIds.length > 0 ? `（另归档 ${goneIds.length} 项云端已无记录）` : "") +
        `！`;
      setProgress(100, `✅ 同步清理完成：${totalToTrash} 项已移入 60 天回收站（随时可点下方撤销还原）！`);
      await refreshStatus();
    }

    nasDelTrashBtn.addEventListener("click", () => {
      if (!matchedAccount) return;
      runGuarded(() => runNasDeletionFlow("trash"));
    });

    nasDelAlbumLink.addEventListener("click", () => {
      if (!matchedAccount) return;
      runGuarded(() => runNasDeletionFlow("album"));
    });

    nasDelArchiveGoneLink.addEventListener("click", () => {
      if (!matchedAccount || activeNasDelGoneIds.length === 0) return;
      runGuarded(async () => {
        const ids = activeNasDelGoneIds.slice();
        await apiCall(apiUrl, apiToken, "POST", "/api/v1/nas-deletions-ack", {
          account: matchedAccount.name,
          google_email: getSignedInEmail(),
          item_ids: ids,
          reason: "nas_deleted_already_gone_in_cloud",
        });
        activeNasDelGoneIds = [];
        setProgress(100, `✅ 已归档 ${ids.length} 项云端已不存在的记录。`);
        await refreshStatus();
      });
    });

    // MAIN BUTTON 1: Incremental / Resumable Scan + Auto-Skip + Fresh Plans!
    scanSyncBtn.addEventListener("click", () => {
      if (!matchedAccount) return;
      runGuarded(() => doScanAndSync(false));
    });

    discardCkptLink.addEventListener("click", async () => {
      if (busy) return;
      await clearScanCheckpoint(getSignedInEmail());
      pendingCheckpoint = null;
      updateButtons();
      setLog("已清除断点，下次将从头开始（保留本地详情缓存加速）。");
    });

    forceFullBtn.addEventListener("click", () => {
      if (!matchedAccount) return;
      if (!window.confirm("确认清空本地详情缓存并强制全量重扫？")) return;
      runGuarded(async () => {
        await clearScanCheckpoint(getSignedInEmail());
        pendingCheckpoint = null;
        await doScanAndSync(true);
      });
    });

    // QUOTA RECLAIM BUTTONS (1A)
    reclaimTrashBtn.addEventListener("click", () => {
      if (!activeReclaimPlan || !matchedAccount) return;
      runGuarded(async () => {
        const planCopy = activeReclaimPlan;
        const accName = planCopy.account || matchedAccount.name;
        let ok = false;
        try {
          ok = await runCleanup(planCopy, "trash", setProgress, () => abortFlag);
        } catch (err) {
          const partialCount = Number(err?.processedCount || 0);
          if (partialCount > 0 && accName) {
            const partialMediaKeys = (planCopy.trash_media_keys || []).slice(0, partialCount);
            const partialItemIds = Array.from(
              new Set(
                (planCopy.actions || [])
                  .slice(0, partialCount)
                  .map((a) => Number(a?.nas_item_id || 0))
                  .filter((id) => id > 0)
              )
            );
            await pruneServerInventoryQuietly(accName, partialMediaKeys);
            if (partialItemIds.length > 0) {
              try {
                await apiCall(apiUrl, apiToken, "POST", "/api/v1/reclaim-requeue", {
                  account: accName,
                  google_email: getSignedInEmail(),
                  item_ids: partialItemIds,
                });
              } catch (_) {
                // ignore best-effort partial sync
              }
            }
          }
          throw err;
        }
        if (!ok) return;
        await gmSet(KEY_LAST_TRASHED_PREFIX + accName, JSON.stringify(planCopy));
        await loadSavedUndo(accName);
        setProgress(90, "旧占空间副本已入回收站，正在同步修剪清单并排入 Pixel 1 重传队列...");
        await pruneServerInventoryQuietly(accName, planCopy.trash_media_keys || []);
        const rq = await apiCall(apiUrl, apiToken, "POST", "/api/v1/reclaim-requeue", {
          account: accName,
          google_email: getSignedInEmail(),
          item_ids: planCopy.requeue_item_ids || [],
        });
        activeReclaimPlan = null;
        reclaimInfo.style.color = "#81c995";
        reclaimInfo.textContent =
          `✅ 洗配额已启动！\n` +
          `• 已移入 60 天回收站：${planCopy.summary?.total_to_trash || 0} 项（释放约 ${fmtSize(planCopy.summary?.reclaim_quota_bytes || 0)}）\n` +
          `• 群晖已重排队：新入队 ${rq.requeued || 0} 项 + 原待传 ${rq.already_pending || 0} 项，Pixel 1 将自动上传免空间原画质版！`;
        reclaimTrashBtn.style.display = "none";
        reclaimAlbumLink.style.display = "none";
        reclaimOpenTrashLink.style.display = "inline-block";
        setProgress(100, "✅ 洗配额完成：旧占空间副本已入回收站，群晖已重新排队等待 Pixel 1 重传！");
        await refreshStatus();
      });
    });

    reclaimAlbumLink.addEventListener("click", () => {
      if (!activeReclaimPlan) return;
      runGuarded(async () => {
        await runCleanup(activeReclaimPlan, "album", setProgress, () => abortFlag);
      });
    });

    // MAIN BUTTON 2: Step A (Album) -> Step B (Trash)
    primaryCleanBtn.addEventListener("click", () => {
      if (!activePlan) return;
      runGuarded(async () => {
        if (!albumCreatedForActivePlan) {
          const ok = await runCleanup(activePlan, "album", setProgress, () => abortFlag);
          if (ok) {
            albumCreatedForActivePlan = true;
            updateButtons();
          }
        } else {
          await executeTrashFlow(activePlan);
        }
      });
    });

    directTrashLink.addEventListener("click", () => {
      if (!activePlan) return;
      runGuarded(() => executeTrashFlow(activePlan));
    });

    undoBtn.addEventListener("click", () => {
      if (!lastTrashedPlan) return;
      runGuarded(async () => {
        const planCopy = lastTrashedPlan;
        const ok = await runCleanup(planCopy, "restore", setProgress, () => abortFlag);
        if (ok && matchedAccount?.name) {
          if (planCopy.plan_kind === "nas_deletions" && Array.isArray(planCopy.ack_item_ids) && planCopy.ack_item_ids.length > 0) {
            try {
              await apiCall(apiUrl, apiToken, "POST", "/api/v1/nas-deletions-restore", {
                account: matchedAccount.name,
                google_email: getSignedInEmail(),
                item_ids: planCopy.ack_item_ids,
              });
            } catch (_) {
              // best-effort DB sync
            }
          }
          await gmSet(KEY_LAST_TRASHED_PREFIX + matchedAccount.name, "");
          lastTrashedPlan = null;
          undoBtn.style.display = "none";
          setLog("✅ 已从回收站全量还原！");
          await refreshStatus();
        }
      });
    });

    // Advanced drawer actions
    cachedPlanBtn.addEventListener("click", () => {
      if (!matchedAccount) return;
      runGuarded(async () => {
        primaryCleanBtn.style.display = "block";
        setProgress(35, "正在读取群晖上次缓存清单的清理计划...");
        const resp = await apiCall(apiUrl, apiToken, "POST", "/api/v1/plan-cleanup", {
          account: matchedAccount.name,
          google_email: getSignedInEmail(),
        });
        renderActivePlan(resp.plan, "ℹ️ 基于群晖上次缓存清单（若刚删过照片，请点蓝色按钮重新扫描）：");
        renderReclaimPlan(resp.reclaim_plan || null);
        setProgress(
          100,
          `已加载缓存计划（清理 ${resp.summary?.total_to_trash || 0} 项 | 洗配额 ${resp.reclaim_summary?.total_to_trash || 0} 项）。`
        );
      });
    });

    dlOnlyBtn.addEventListener("click", () => {
      runGuarded(async () => {
        const email = getSignedInEmail();
        const accName =
          matchedAccount?.name || (window.prompt(`当前邮箱：${email}\n请输入本地账号名（如 alice 或 bob）：`, "") || "").trim();
        if (!accName) throw new Error("已取消。");
        const payload = await extractCloudInventory(accName, setProgress, () => abortFlag);
        const fname = downloadJson(payload);
        setProgress(100, `✅ 已下载本地备份：${fname}`);
      });
    });

    fileInput.addEventListener("change", async () => {
      const file = fileInput.files?.[0];
      if (!file) return;
      try {
        primaryCleanBtn.style.display = "block";
        renderActivePlan(JSON.parse(await file.text()), `已载入本地计划：${file.name}`);
      } catch (err) {
        setLog(`❌ 本地计划无效：${err?.message || err}`, true);
      }
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", buildUI);
  } else {
    buildUI();
  }
})();
