/**
 * Pixel Photo Sync — Google Photos 只读云端全库清单导出脚本（Fail-Closed 加固版）
 * 用法：在已登录 https://photos.google.com 主图库页的 Chrome DevTools Console 粘贴运行。
 * 100% 只读操作，严格校验 RPC 响应、账号邮箱、页面路径与补齐完整性，绝不静默截断。
 */
(async () => {
  if (!/^\/(u\/\d+\/?)?$/.test(window.location.pathname)) {
    throw new Error(`请切换到 Google Photos 主图库首页 (https://photos.google.com/ 或 /u/N/) 再运行，当前路径为 ${window.location.pathname}`);
  }
  const g = window.WIZ_global_data;
  if (!g || !g.SNlM0e || !g.FdrFJe || !g.cfb2h) {
    throw new Error("未检测到 Google Photos 登录态，请在已登录的 https://photos.google.com 页面运行。");
  }
  const signedInEmail = String(g.oPEP7c || "").trim();
  if (!signedInEmail || !signedInEmail.includes("@")) {
    throw new Error(`无法读取当前登录 Google 邮箱 (WIZ_global_data.oPEP7c=${signedInEmail || "空"})，拒绝导出以防双账号串号。请刷新主图库页后重试。`);
  }
  const ACCOUNT_LABEL = (prompt(`当前登录 Google 账号：${signedInEmail}\n请手动输入对应的本地账号名（如 alice 或 bob，无默认值以防误选）：`, "") || "").trim();
  if (!ACCOUNT_LABEL) {
    throw new Error("已取消导出（账号名为空）。");
  }
  console.log(`[pixel-sync] 账号映射核对：Google 邮箱 "${signedInEmail || "未知"}" <==> 本地账号 "${ACCOUNT_LABEL}"`);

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
        await sleep(2000 * attempt);
        return rpc(rpcid, requestData, attempt + 1);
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

  // 1) Traverse full library + archive via lcxiM (500/page)
  const itemsByKey = new Map();
  const seenPageIds = new Set();
  let pageId = null;
  let pageNum = 0;
  console.log(`[pixel-sync] 开始只读扫描 Google Photos 图库 (${ACCOUNT_LABEL} / ${signedInEmail || "unknown"})...`);
  while (true) {
    pageNum += 1;
    const data = await rpc("lcxiM", [pageId, null, 500, null, 1, 3]);
    if (!Array.isArray(data)) {
      throw new Error(`lcxiM 第 ${pageNum} 页返回结构异常，中止导出。`);
    }
    const list = Array.isArray(data[0]) ? data[0] : [];
    for (const raw of list) {
      const mediaKey = raw?.[0];
      if (!mediaKey || itemsByKey.has(mediaKey)) continue;
      const tail = raw?.at?.(-1);
      const isOwned = Array.isArray(raw?.[7]) && raw[7].length > 0
        ? raw[7].filter((sub) => Array.isArray(sub) && sub.includes(27)).length === 0
        : false; // fail-closed: unknown/empty ownership is NOT treated as owned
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
    console.log(`[pixel-sync] 第 ${pageNum} 页完成，已收集 ${itemsByKey.size} 条...`);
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

  // 2) Enrich fileName, exact byte size, takesUpSpace, isOriginalQuality via EWgK9e (2000/batch)
  const allKeys = Array.from(itemsByKey.keys());
  const BATCH = 2000;
  const emptyFlags = [
    null, null, null, null, null, null, null, null, null, null, null, null,
    null, null, null, null, null, null, null, null, null, null, null, null,
    [], null, null, null, null, null, null, null, null, null, null, [],
  ];
  let enrichedCount = 0;
  for (let i = 0; i < allKeys.length; i += BATCH) {
    const chunk = allKeys.slice(i, i + BATCH);
    const req = [[[chunk.map((k) => [k])], [emptyFlags]]];
    const resp = await rpc("EWgK9e", req);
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
      const sizeVal = typeof meta?.[9] === "number" && Number.isFinite(meta[9]) && meta[9] >= 0 && meta[9] < 1e12 ? meta[9] : null;
      target.fileName = fileName;
      target.size = sizeVal;
      target.takesUpSpace = quotaTail?.[0] == null ? null : quotaTail[0] === 1;
      target.spaceTaken = quotaTail?.[1] ?? null;
      target.isOriginalQuality = quotaTail?.[2] === 2 ? true : (quotaTail?.[2] === 1 ? false : null);
      if (fileName !== null && sizeVal !== null) {
        enrichedCount += 1;
      }
    }
    console.log(`[pixel-sync] 详情补齐进度：${Math.min(i + BATCH, allKeys.length)} / ${allKeys.length} (成功补齐 ${enrichedCount})`);
    await sleep(400);
  }

  if (allKeys.length > 0 && enrichedCount < allKeys.length * 0.95) {
    throw new Error(`详情补齐严重缺失 (${enrichedCount}/${allKeys.length})，拒绝导出残缺文件。`);
  }

  const payload = {
    account: ACCOUNT_LABEL,
    google_email: signedInEmail,
    source_path: window.location.pathname,
    exported_at: new Date().toISOString(),
    total: itemsByKey.size,
    enriched: enrichedCount,
    items: Array.from(itemsByKey.values()),
  };
  const blob = new Blob([JSON.stringify(payload)], { type: "application/json" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = `cloud_inventory_${ACCOUNT_LABEL}_${new Date().toISOString().slice(0, 10)}.json`;
  a.click();
  console.log(`[pixel-sync] ✅ 导出校验通过！映射 [${signedInEmail || "未知"} <-> ${ACCOUNT_LABEL}]，共 ${payload.total} 条（补齐 ${enrichedCount} 条），请拷贝到 <YOUR_NAS>:/volume1/docker/pixel-photo-sync/data/`);
})();
