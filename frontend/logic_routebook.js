// 路书编辑器纯函数：与 app.js 的路书视图逐行对应，拆出以便 node:test 无浏览器测试。
// 数据契约：后端 store 序列化器（routebook detail：name/mode/points/stops/geometry/mileage_km/
// mileage_manual；point：name/lat/lng/pos_kind/stop_type/stop_name/stop_note）。

export const MODES = ["driving", "cycling", "walking"];

export const MODE_LABELS = { driving: "自驾", cycling: "骑行", walking: "徒步" };

// 备选路线（routeCandidates）为临时预览态。除白名单动作外，任何状态变更（点/线/
// 模式/手绘/覆盖…）都让候选失效——避免采到与当前点集无关的旧候选（P2-13）。
const ROUTE_CAND_KEEP_ACTIONS = new Set([
  "setRouteCandidates",
  "pickRouteCandidate",
  "selectRouteCandidate", // 切换选中候选（换当前线）要保留候选集合
  "adoptRouteCandidate", // 采用要消费候选，故保留
  "clearRouteCandidates",
  "setRbPlaces",
  "setError",
  "setNav",
  "saved",
]);

export const STOP_TYPE_LABELS = {
  charging: "充电",
  fuel: "加油",
  scene: "景点",
  lodging: "食宿",
};

export function modeLabel(mode) {
  return MODE_LABELS[mode] || mode || "—";
}

// 地名匹配纯函数（可测）：在当前城市地点池 rbPlaces 里按输入名找候选，支持
// "成都广都" / "成都 广都" / "都江堰南桥" 三种"城市前缀+地点名"消歧写法（带空格 / 无空格连写）。
// 同时支持城市名本身作端点。返回 {matched?: place|city, candidates: array, cityId?: number}
//   - 单匹配（含城市名精确）→ matched 直接给
//   - 多匹配 → candidates（{id,name,kind,lat,lng,source:'place'|'city'}）由 UI 下拉点选
//   - 零匹配 → matched/candidates 都空，UI 提示"用地图选点"
export function matchPlaceName(input, rbPlaces, rbCities) {
  const places = rbPlaces || [];
  const cities = rbCities || [];
  const raw = (input || "").trim();
  if (!raw) return { matched: null, candidates: [], cityId: null };
  const norm = (x) => (x || "").trim();
  const eq = (a, b) => norm(a) === norm(b);
  // 整串等于某城市名 → 城市本身作端点（城市中心坐标），不切城。
  const cityExact = cities.find((c) => eq(c.name, raw));
  if (cityExact) {
    return {
      matched: { id: cityExact.id, name: cityExact.name, lat: cityExact.lat, lng: cityExact.lng, source: "city" },
      candidates: [],
      cityId: null,
    };
  }
  // 拆"城市前缀"：优先空格分隔("成都 广都")；其次无空格连写("成都广都"/"都江堰南桥")，
  // 取最长城市名前缀（避免"成都" vs "成都某某"歧义）。剩余作 placeName 在该城市下匹配。
  let placeName = raw;
  let scopeCityId = null;
  const spaceIdx = raw.indexOf(" ");
  if (spaceIdx > 0) {
    const head = raw.slice(0, spaceIdx);
    const tail = raw.slice(spaceIdx + 1).trim();
    const cHit = cities.find((c) => c.name === head);
    if (cHit && tail) {
      placeName = tail;
      scopeCityId = cHit.id;
    }
  }
  if (scopeCityId == null) {
    // 无空格连写：在所有城市名里找最长前缀命中
    let best = null;
    for (const c of cities) {
      if (c.name && raw.startsWith(c.name) && raw.length > c.name.length) {
        if (!best || c.name.length > best.name.length) best = c;
      }
    }
    if (best) {
      placeName = raw.slice(best.name.length).trim();
      scopeCityId = best.id;
    }
  }
  // 在地点池里匹配（按 scopeCityId 收窄，否则按当前 rbPlaces 全集 = 当前城市）
  const scope = scopeCityId != null ? places.filter((p) => p.cityId === scopeCityId) : places;
  const exact = scope.filter((p) => eq(p.name, placeName));
  const partial = scope.filter((p) => !eq(p.name, placeName) && norm(p.name).includes(placeName));
  // 去重（同名同坐标只留一个），避免候选列表出现重复项
  const seen = new Set();
  const cands = [...exact, ...partial].filter((p) => {
    const k = `${p.name}|${Math.round((p.lat ?? 0) * 1e5)}|${Math.round((p.lng ?? 0) * 1e5)}`;
    if (seen.has(k)) return false;
    seen.add(k);
    return true;
  });
  if (cands.length === 1) {
    const p = cands[0];
    return {
      matched: { id: p.id, name: p.name, lat: p.lat, lng: p.lng, kind: p.kind, source: "place" },
      candidates: [],
      cityId: scopeCityId,
    };
  }
  return {
    matched: null,
    candidates: cands.slice(0, 8).map((p) => ({
      id: p.id, name: p.name, lat: p.lat, lng: p.lng, kind: p.kind, source: "place",
    })),
    cityId: scopeCityId,
  };
}

export function stopLabel(p) {
  return p && p.stop_type ? STOP_TYPE_LABELS[p.stop_type] || p.stop_type : null;
}

// 点位角色文案。**序号必须与面板模板逐字对齐**（app.js 的起点/途经/终点三行）：
// 非环线面板渲染 points.slice(1,-1)、第 i 项写"途经 i+1"；环线渲染 points.slice(1)，
// 同样写"途经 i+1"。两者换算到全数组下标都是 index，故这里直接用 index。
export function markerRole(index, total, loopMode) {
  if (loopMode) return index === 0 ? "环形起点" : `途经${index}`;
  if (index === 0) return "起点";
  if (index === total - 1) return "终点";
  return `途经${index}`;
}

// 地图浮标文案："起点·广都"；未命名时只留角色（不留一个空的破折号）。
export function markerLabel(point, index, total, loopMode) {
  const role = markerRole(index, total, loopMode);
  const name = ((point && point.name) || "").trim();
  return name ? `${role}·${name}` : role;
}

// 后端 point → 编辑器点（snake → camel + hasCoords）
export function normalizePoints(rawPoints) {
  return (rawPoints || []).map((p) => ({
    id: p.id,
    name: p.name || "",
    lat: p.lat ?? null,
    lng: p.lng ?? null,
    posKind: p.pos_kind || "none",
    hasCoords: p.lat != null && p.lng != null,
    stopType: p.stop_type || null,
    stopName: p.stop_name || "",
    stopNote: p.stop_note || "",
    // 输入失焦后该点的候选地点（同城市同名/子串匹配 + 在线兜底），用于下拉点选。
    candidates: [],
    // 在线地理编码进行中标志：避免本地零匹配时 UI 误显"未匹配"，
    // 实际仍在等在线结果回来。
    searching: false,
  }));
}

// 编辑器点 → API 载荷（camel → snake；去掉纯前端 id）
export function pointsToPayload(points) {
  return (points || []).map((p) => ({
    name: p.name || "",
    lat: p.lat ?? null,
    lng: p.lng ?? null,
    pos_kind: p.posKind || "none",
    stop_type: p.stopType || null,
    stop_name: p.stopName || "",
    stop_note: p.stopNote || "",
  }));
}

// 后端 loop_center（{name,lat,lng}|null）→ 编辑器 loopCenter 形态；无坐标 → null。
function _loopCenterFromBook(lc) {
  if (!lc || typeof lc !== "object") return null;
  const lat = lc.lat ?? null;
  const lng = lc.lng ?? null;
  const has = lat != null && lng != null;
  if (!has) return null;
  return {
    name: lc.name || "",
    lat,
    lng,
    posKind: "exact",
    hasCoords: true,
    candidates: [],
    searching: false,
  };
}

export function emptyEditorState() {
  return {
    id: null,
    name: "",
    mode: "driving",
    loopMode: false, // 环线模式：起终点合并为单锚点，规划走 /planner/loop
    // 环绕中心（环线模式下）：一个"要被环包围的点"（景区/湖心），可无路网。
    // 有坐标 → 规划走"包围该点的最小环"（见 loopPlanGate：无途经点时必填才规划）。
    // 不落库（与 loopMode 一致），load/draftNew 均重置。
    loopCenter: null,
    points: [],
    stops: [],
    line: null,
    source: "engine",
    overrideGeo: null,
    drawMode: false,
    mileageKm: null,
    mileageManual: false,
    durationMin: null, // 预估骑行/行驶时间（分钟）——随选线/规划刷新，随保存落库
    dirty: false,
    error: "",
    nav: null,
    // 段级手绘覆盖 { "<minPointId>:<maxPointId>": {a,b,line} }——引擎基线上手绘段。
    manualSegments: {},
    // 路书编辑器当前地图所选城市（独立于看板 filters.cityId）。
    cityId: null,
    // 当前城市下的地点池（{id,name,lat,lng,kind,cityId}）— setEditorCity 时由 app.js 注入。
    rbPlaces: [],
    // 城市池（ cityNameMatch 用）。
    rbCities: [],
    // 备选路线临时预览（后端 /alternatives 返回 [{line, distanceKm}]；不入库，采用后清空）。
    routeCandidates: [],
    selectedCandidateIdx: null,
  };
}

// 环线规划触发门槛（纯函数，可测）：决定 loop 模式是否该发 /planner/loop。
// 规则：
//   - 必须给「环形起点」（锚点，带坐标）；缺起点一律不规划。
//   - 无途经点时还必须设「环绕中心」——否则后端按"过锚点现成环"自动生成，
//     多半不符合预期且白耗算力（用户明确：只有设了环绕中心 + 起点才触发）。
//   - 有途经点 = 用户手动勾勒闭合链，放行（不强制环绕中心）。
// 返回 {ok:true}，或 {ok:false, reason:"no-anchor"|"no-center"}。
export function loopPlanGate(state) {
  const s = state || {};
  const located = (s.points || []).filter((p) => p.lat != null && p.lng != null);
  if (!located.length) return { ok: false, reason: "no-anchor" };
  const hasCenter = !!(s.loopCenter && s.loopCenter.hasCoords);
  const hasWaypoints = located.length >= 2;
  if (!hasCenter && !hasWaypoints) return { ok: false, reason: "no-center" };
  return { ok: true };
}

// 环绕中心面板/标记的基础可见性（纯函数，可测）：环线模式，且是新建草稿（无 id）或用户已改动（dirty）。
// 仅"查看"一本已保存且未改动的书 → false（隐藏）。会话级 latch（露出后保持）由 app.js 叠加。
export function loopCenterBaseVisible(state) {
  const s = state || {};
  return !!s.loopMode && (s.id == null || !!s.dirty);
}

// 编辑器状态机（纯函数；每次 dispatch 返回新状态）
export function editorReducer(state, action) {
  const s0 = state || emptyEditorState();
  // 备选路线为临时预览态：非白名单动作 → 原状态拷贝上先清空候选（见 ROUTE_CAND_KEEP_ACTIONS）。
  const s = ROUTE_CAND_KEEP_ACTIONS.has(action.type)
    ? s0
    : { ...s0, routeCandidates: [], selectedCandidateIdx: null };
  switch (action.type) {
    case "load": {
      const book = action.book || {};
      const points = normalizePoints(book.points);
      const geo = book.geometry && book.geometry.geojson ? book.geometry.geojson : null;
      const source = (book.geometry && book.geometry.source) || "engine";
      return {
        ...emptyEditorState(),
        id: book.id ?? null,
        name: book.name || "",
        mode: book.mode || "driving",
        // 环线模式：直接读显式字段（不再按几何首尾闭合反推）。
        loopMode: !!book.loop,
        // 环绕中心：后端 {name,lat,lng}|null → 编辑器形态（恢复 hasCoords → 重开即可重算）。
        loopCenter: _loopCenterFromBook(book.loop_center),
        points,
        stops: (book.stops || []).map((x) => ({ ...x })),
        line: source === "engine" ? geo : null,
        overrideGeo: source === "override" ? geo : null,
        mileageKm: book.mileage_km ?? null,
        mileageManual: !!book.mileage_manual,
        durationMin: book.duration_min ?? null,
        // 保留 app 注入的城市作用域（重算/保存回 load 不应丢城市上下文）。
        cityId: s.cityId ?? null,
        rbPlaces: s.rbPlaces || [],
        rbCities: s.rbCities || [],
        // 段级手绘（book.manual_segments 解析 dict）
        manualSegments: book.manual_segments || {},
      };
    }
    case "setName":
      return { ...s, name: action.name || "", dirty: true };
    case "setMode": {
      return { ...s, mode: action.mode, dirty: true };
    }
    case "setLoopMode":
      // 环线开关：points 保持 [锚点, ...途经]（无独立终点槽）；保存/回载走显式 loop 字段。
      return { ...s, loopMode: !!action.on, dirty: true };
    case "setLoopCenter": {
      // 设环绕中心（地图选点/坐标）。name 缺省置空，等反查回填（renameLoopCenter）。
      const has = action.lat != null && action.lng != null;
      return {
        ...s,
        loopCenter: {
          name: action.name || "",
          lat: action.lat ?? null,
          lng: action.lng ?? null,
          posKind: has ? "exact" : "none",
          hasCoords: has,
          candidates: [],
          searching: false,
        },
        dirty: true,
      };
    }
    case "setLoopCenterName": {
      // 输入地名：匹配当前城市地点池（比照 setPointName）；零匹配清坐标（强制地图选点）。
      const m = matchPlaceName(action.name, s.rbPlaces, s.rbCities);
      const base = s.loopCenter || {};
      let center;
      if (m.matched) {
        center = {
          name: action.name,
          lat: m.matched.lat,
          lng: m.matched.lng,
          posKind: m.matched.source === "city" ? "city" : "exact",
          hasCoords: m.matched.lat != null && m.matched.lng != null,
          candidates: [],
          searching: false,
        };
      } else {
        const hasCands = m.candidates.length > 0;
        center = {
          ...base,
          name: action.name,
          candidates: m.candidates,
          lat: hasCands ? base.lat ?? null : null,
          lng: hasCands ? base.lng ?? null : null,
          hasCoords: hasCands ? !!base.hasCoords : false,
          posKind: hasCands ? base.posKind || "none" : "none",
          searching: !hasCands,
        };
      }
      return { ...s, loopCenter: center, dirty: true, _pendingCityId: m.cityId };
    }
    case "pickLoopCenterCandidate": {
      const c = action.candidate;
      return {
        ...s,
        loopCenter: {
          name: c.name,
          lat: c.lat,
          lng: c.lng,
          posKind: c.source === "city" ? "city" : "exact",
          hasCoords: c.lat != null && c.lng != null,
          candidates: [],
          searching: false,
        },
        dirty: true,
      };
    }
    case "renameLoopCenter":
      // 反查地名回填（仅中心点存在时）。
      if (!s.loopCenter) return s;
      return { ...s, loopCenter: { ...s.loopCenter, name: action.name || "", searching: false }, dirty: true };
    case "clearLoopCenter":
      return { ...s, loopCenter: null, dirty: true };
    case "setManualSegments":
      // 段级手绘覆盖整体替换（保存重算用）
      return { ...s, manualSegments: action.segments || {}, dirty: true };
    case "setEditorCity":
      // 切换地图所选城市 + 注入该城市地点池。清空所有点的候选（旧候选跨城失效）。
      return {
        ...s,
        cityId: action.cityId ?? null,
        rbPlaces: action.rbPlaces || [],
        rbCities: action.rbCities || s.rbCities,
        points: s.points.map((p) => ({ ...p, candidates: [] })),
        // 打开书时 app.js 会自动注入默认城市池（auto）→ 不算用户改动。
        ...(action.auto ? {} : { dirty: true }),
      };
    case "setRbPlaces":
      // 城市地点池（异步）就绪时刷新，不动其余状态。
      return {
        ...s,
        rbPlaces: action.rbPlaces || [],
        rbCities: action.rbCities || s.rbCities,
      };
    case "setPointName": {
      // 输入名匹配当前城市地点池；零匹配清坐标（强制地图选点）。
      // idx 指向 points 数组下标（routebook 点序，已含端点）。
      const idx = action.idx;
      if (idx == null || idx < 0 || idx >= s.points.length) return s;
      const cur = s.points[idx];
      const m = matchPlaceName(action.name, s.rbPlaces, s.rbCities);
      const pts = s.points.map((p) => ({ ...p }));
      if (m.matched) {
        pts[idx] = {
          ...cur,
          name: action.name,
          lat: m.matched.lat,
          lng: m.matched.lng,
          posKind: m.matched.source === "city" ? "city" : "exact",
          hasCoords: m.matched.lat != null && m.matched.lng != null,
          candidates: [],
        };
      } else {
        // 零匹配 → 清坐标（强制定位方式），但保留候选列表（多匹配）与输入名。
        const hasCands = m.candidates.length > 0;
        pts[idx] = {
          ...cur,
          name: action.name,
          candidates: m.candidates,
          // 多匹配时坐标仍不清（等用户从候选点选）；零匹配时清掉避免无效放行。
          lat: hasCands ? cur.lat : null,
          lng: hasCands ? cur.lng : null,
          hasCoords: hasCands ? cur.hasCoords : false,
          posKind: hasCands ? cur.posKind : "none",
          // 本地零匹配时挂"在线搜索中"标志，等 app.js geocode 回来覆盖。
          searching: !hasCands,
        };
      }
      // 若用户输入"成都广都"且解析出 cityId（断言跨城），用 _pendingCityId 让 app.js 联动切城
      return { ...s, points: pts, dirty: true, _pendingCityId: m.cityId };
    }
    case "pickCandidate": {
      // 用户从候选下拉点选具体地点 → 填坐标、清候选。
      const idx = action.idx;
      if (idx == null || idx < 0 || idx >= s.points.length) return s;
      const cur = s.points[idx];
      const pts = s.points.map((p) => ({ ...p }));
      pts[idx] = {
        ...cur,
        name: action.candidate.name,
        lat: action.candidate.lat,
        lng: action.candidate.lng,
        posKind: action.candidate.source === "city" ? "city" : "exact",
        hasCoords: action.candidate.lat != null && action.candidate.lng != null,
        candidates: [],
        searching: false,
      };
      return { ...s, points: pts, dirty: true };
    }
    case "setCandidates": {
      // app.js 在本地零匹配时调在线 geocode，把在线候选注入该点候选列表（不清坐标：
      // 在线 solo 命中由 pickCandidate 完成；多候选等用户点选）。无论命中与否清 searching。
      const idx = action.idx;
      if (idx == null || idx < 0 || idx >= s.points.length) return s;
      const pts = s.points.map((p) => ({ ...p }));
      pts[idx] = { ...pts[idx], candidates: action.candidates || [], searching: false };
      return { ...s, points: pts, dirty: true };
    }
    case "clearSearching": {
      // 在线 geocode 失败/超时/空结果 → 清 searching 标志，UI 显示"未匹配用地图选点"。
      const idx = action.idx;
      if (idx == null || idx < 0 || idx >= s.points.length) return s;
      const pts = s.points.map((p) => ({ ...p }));
      pts[idx] = { ...pts[idx], searching: false };
      return { ...s, points: pts, dirty: false };
    }
    case "addPoint": {
      // 地图点击智能分流：
      // - 0 点 → 起点
      // - 1 点 → 终点
      // - ≥2 点 → 插到终点前一位作途经（保留起点/终点为端点）
      // 兼容旧调用方传 action.role="start"/"end"/"waypoint" 显式指定。
      // lat/lng 可为 null（手动"添加途经点"按钮的占位行，待用户填坐标）。
      const pts = s.points.map((p) => ({ ...p }));
      const hasCoords = action.lat != null && action.lng != null;
      const np = {
        id: action.id,
        name: action.name || "",
        lat: action.lat ?? null,
        lng: action.lng ?? null,
        posKind: hasCoords ? "exact" : "none",
        hasCoords,
        stopType: null,
        stopName: "",
        stopNote: "",
      };
      const role = action.role;
      let at;
      if (s.loopMode) {
        // 环线：没有"终点"槽，新增点一律追加到末位（锚点 + 途经）
        at = pts.length;
      } else if (role === "start") at = 0;
      else if (role === "end") at = pts.length;
      else if (role === "waypoint") at = Math.max(1, pts.length - 1);
      else if (pts.length === 0) at = 0;
      else if (pts.length === 1) at = 1;
      else at = pts.length - 1;
      // 途经点默认名："途经点 N"（N = 途经序号），避免地图选点后名称为空不便理解。
      if (!action.name && at >= 1 && role !== "end") {
        const isWaypoint = role === "waypoint" || (pts.length >= 2 && at < pts.length);
        if (isWaypoint) np.name = `途经点 ${at}`;
      }
      pts.splice(at, 0, np);
      return { ...s, points: pts, dirty: true };
    }
    case "undoLastPoint": {
      // 撤销最近一次加点（浮动撤销条用）。不动其余点的顺序与 id。
      if (!s.points.length) return s;
      const pts = s.points.map((p) => ({ ...p }));
      pts.pop();
      return { ...s, points: pts, dirty: true };
    }
    case "clearEndpoint": {
      // 清空起点或终点（action.which="start"|"end"）。
      // 清起点：移除首点，原第二点升为起点；清终点：移除末点。
      const pts = s.points.map((p) => ({ ...p }));
      if (action.which === "start" && pts.length) pts.shift();
      else if (action.which === "end" && pts.length) pts.pop();
      else return s;
      return { ...s, points: pts, dirty: true };
    }
    case "setEndpoint": {
      // 起点/终点改名（action.which="start"|"end"）。
      const pts = s.points.map((p) => ({ ...p }));
      if (action.which === "start" && pts.length) pts[0] = { ...pts[0], name: action.name || "" };
      else if (action.which === "end" && pts.length) pts[pts.length - 1] = { ...pts[pts.length - 1], name: action.name || "" };
      else return s;
      return { ...s, points: pts, dirty: true };
    }
    case "setEndpointCoord": {
      // 起点/终点手动输入坐标（action.which="start"|"end"，lat/lng 可单字段）。
      // 空串→null；任一非空则该点 hasCoords=true。
      const pts = s.points.map((p) => ({ ...p }));
      let idx = -1;
      if (action.which === "start" && pts.length) idx = 0;
      else if (action.which === "end" && pts.length) idx = pts.length - 1;
      else return s;
      const cur = pts[idx];
      const lat = action.lat !== undefined ? (action.lat === "" || action.lat == null ? null : Number(action.lat)) : cur.lat;
      const lng = action.lng !== undefined ? (action.lng === "" || action.lng == null ? null : Number(action.lng)) : cur.lng;
      const hasCoords = lat != null && lng != null && !Number.isNaN(lat) && !Number.isNaN(lng);
      pts[idx] = { ...cur, lat, lng, posKind: hasCoords ? "exact" : "none", hasCoords };
      return { ...s, points: pts, dirty: true };
    }
    case "movePoint": {
      // 拖动 marker 或手动改途经点坐标。lat/lng 都给到。
      const i = s.points.findIndex((p) => p.id === action.id);
      if (i < 0) return s;
      const pts = s.points.map((p) => ({ ...p }));
      pts[i] = { ...pts[i], lat: action.lat, lng: action.lng, posKind: "exact", hasCoords: true };
      return { ...s, points: pts, dirty: true };
    }
    case "setWaypointCoord": {
      // 途经点手动输入坐标（单字段更新；空串→null）。
      const i = s.points.findIndex((p) => p.id === action.id);
      if (i < 0) return s;
      const pts = s.points.map((p) => ({ ...p }));
      const cur = pts[i];
      const lat = action.lat !== undefined ? (action.lat === "" || action.lat == null ? null : Number(action.lat)) : cur.lat;
      const lng = action.lng !== undefined ? (action.lng === "" || action.lng == null ? null : Number(action.lng)) : cur.lng;
      const hasCoords = lat != null && lng != null && !Number.isNaN(lat) && !Number.isNaN(lng);
      pts[i] = { ...cur, lat, lng, posKind: hasCoords ? "exact" : "none", hasCoords };
      return { ...s, points: pts, dirty: true };
    }
    case "removePoint":
      return { ...s, points: s.points.filter((p) => p.id !== action.id), dirty: true };
    case "reorderWaypoint": {
      // 途经点拖拽换序：把 id 对应点移到 toIndex（只允许在途经区间 1..len-2 内移动，
      // 起点 index 0 / 终点末位不动）。
      const from = s.points.findIndex((p) => p.id === action.id);
      if (from < 1 || from > s.points.length - 2) return s;
      let to = action.toIndex;
      to = Math.max(1, Math.min(s.points.length - 2, to));
      if (to === from) return s;
      const pts = s.points.map((p) => ({ ...p }));
      const [moved] = pts.splice(from, 1);
      pts.splice(to, 0, moved);
      return { ...s, points: pts, dirty: true };
    }
    case "setStopType": {
      const i = s.points.findIndex((p) => p.id === action.id);
      if (i < 0) return s;
      const pts = s.points.map((p) => ({ ...p }));
      pts[i] = { ...pts[i], stopType: action.stopType || null };
      return { ...s, points: pts, dirty: true };
    }
    case "renamePoint": {
      const i = s.points.findIndex((p) => p.id === action.id);
      if (i < 0) return s;
      const pts = s.points.map((p) => ({ ...p }));
      pts[i] = { ...pts[i], name: action.name || "" };
      return { ...s, points: pts, dirty: true };
    }
    case "setManualMileage":
      return { ...s, mileageKm: action.km ?? null, mileageManual: action.km != null, dirty: true };
    case "setDrawMode":
      return { ...s, drawMode: !!action.on, dirty: true };
    case "drawVertex": {
      const coords = s.overrideGeo && s.overrideGeo.coordinates ? s.overrideGeo.coordinates.slice() : [];
      coords.push([action.lng, action.lat]);
      return { ...s, overrideGeo: { type: "LineString", coordinates: coords }, source: "override", dirty: true };
    }
    case "applyOverride":
      return { ...s, line: s.overrideGeo, source: "override", drawMode: false, dirty: true };
    case "clearOverride":
      return { ...s, overrideGeo: null, line: null, source: "engine", drawMode: false, dirty: true };
    case "setNav":
      // 导航交接结果：不视为"改动"（保持现有 dirty，不清不置）。
      return { ...s, nav: action.nav };
    case "setError":
      // 提示语变化不是"改动"：保留原 dirty（此前会误清用户改动）。
      return { ...s, error: action.error || "" };
    case "saved":
      return { ...s, dirty: false };
    case "setRouteCandidates":
      // 注入备选路线预览（后端 /alternatives 对应）；重选时重置高亮。
      return { ...s, routeCandidates: action.candidates || [], selectedCandidateIdx: null };
    case "pickRouteCandidate": {
      // 仅在候选面板"采用/高亮"时用——只设 selectedCandidateIdx，不动 line（换线由
      // app.js 在 PATCH 成功回调里 load 完成，P1-4）。
      if (!s.routeCandidates.length) return s;
      const idx = Number(action.idx);
      if (!Number.isInteger(idx) || idx < 0 || idx >= s.routeCandidates.length) return s;
      return { ...s, selectedCandidateIdx: idx };
    }
    case "clearRouteCandidates":
      return { ...s, routeCandidates: [], selectedCandidateIdx: null };
    case "selectRouteCandidate": {
      // 选中某条候选 = 立即成为当前线（保存/导出/海拔剖面都用它），候选集合保留 → 可反复切换。
      // 与 adoptRouteCandidate 的区别：不消费候选（不清空），供"点地图线路即切换"用。
      if (!s.routeCandidates.length) return s;
      const idx = Number(action.idx);
      if (!Number.isInteger(idx) || idx < 0 || idx >= s.routeCandidates.length) return s;
      const cand = s.routeCandidates[idx];
      return {
        ...s,
        line: cand.line,
        source: "engine",
        mileageKm: cand.distanceKm ?? s.mileageKm,
        mileageManual: false,
        durationMin: cand.timeMin ?? s.durationMin,
        selectedCandidateIdx: idx,
        // 自动规划选中默认候选（open/重算）不算用户改动；用户点候选才算。
        ...(action.auto ? {} : { dirty: true }),
      };
    }
    case "draftNew":
      // 列表"新建"→ 本地草稿（不进库，草稿→提交保存）：mode 在新建时定死并锁定。
      return {
        ...emptyEditorState(),
        name: action.name || "",
        mode: action.mode || "driving",
        dirty: true,
      };
    case "setPlannedLine":
      // 无状态"规划"结果落本地 line（保存才写库）：engine 来源 + 里程（非手动）。
      return {
        ...s,
        line: action.line || null,
        source: "engine",
        mileageKm: action.distanceKm ?? null,
        mileageManual: false,
        durationMin: action.timeMin ?? null,
        dirty: true,
      };
    case "adoptRouteCandidate": {
      // 采用备选 = 本地换线（不 PATCH，随保存落库）；采用后清候选。
      if (!s.routeCandidates.length) return s;
      const idx = Number(action.idx);
      if (!Number.isInteger(idx) || idx < 0 || idx >= s.routeCandidates.length) return s;
      const cand = s.routeCandidates[idx];
      return {
        ...s,
        line: cand.line,
        source: "engine",
        mileageKm: cand.distanceKm ?? null,
        mileageManual: false,
        durationMin: cand.timeMin ?? null,
        routeCandidates: [],
        selectedCandidateIdx: null,
        dirty: true,
      };
    }
    default:
      return s;
  }
}
// ---------- 海拔剖面 / 爬坡单元几何工具（纯函数，供海拔曲线 + 地图高亮用） ----------

// 地图"重新选点"起/终点（含环线锚点）时是否应刷新地名：落点距原点 > thresholdKm
// 视为换点（旧地名已不适用），否则视为原地微调（保留原输入名）。
// 缺坐标（空占位行）→ false：由调用方另走"新建点命名"路径。
export function shouldRefreshPointName(oldPoint, lat, lng, thresholdKm = 1) {
  if (!oldPoint || oldPoint.lat == null || oldPoint.lng == null) return false;
  if (lat == null || lng == null) return false;
  return haversineKm(oldPoint.lat, oldPoint.lng, lat, lng) > thresholdKm;
}

// 两点大圆距离(km)。
export function haversineKm(lat1, lng1, lat2, lng2) {
  const R = 6371;
  const toRad = (d) => (d * Math.PI) / 180;
  const p1 = toRad(lat1);
  const p2 = toRad(lat2);
  const dp = p2 - p1;
  const dl = toRad(lng2 - lng1);
  const a = Math.sin(dp / 2) ** 2 + Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) ** 2;
  return 2 * R * Math.asin(Math.min(1, Math.sqrt(a)));
}

// 折线（[[lng,lat],...]）各顶点的累计距离(km)，cum[0]=0。
export function cumulativeKm(coords) {
  const cum = [0];
  for (let i = 1; i < coords.length; i++) {
    cum.push(cum[i - 1] + haversineKm(coords[i - 1][1], coords[i - 1][0], coords[i][1], coords[i][0]));
  }
  return cum;
}

// 在累计距离 cum 上求 km 处的插值点 [lng,lat]（超出范围返回 null）。
function interpAtKm(coords, cum, km) {
  const total = cum[cum.length - 1];
  if (km < -1e-9 || km > total + 1e-9) return null;
  if (km <= 0) return coords[0].slice();
  if (km >= total) return coords[coords.length - 1].slice();
  let i = 1;
  while (i < cum.length && cum[i] < km) i++;
  const seg = cum[i] - cum[i - 1];
  const t = seg > 0 ? (km - cum[i - 1]) / seg : 0;
  return [
    coords[i - 1][0] + (coords[i][0] - coords[i - 1][0]) * t,
    coords[i - 1][1] + (coords[i][1] - coords[i - 1][1]) * t,
  ];
}

// 按累计距离 [d0,d1](km) 切出折线子段（含插值端点）；不足 2 点 → []。
export function sliceLineByKm(coords, d0, d1) {
  if (!coords || coords.length < 2) return [];
  const dx0 = Math.min(d0, d1);
  const dx1 = Math.max(d0, d1);
  const cum = cumulativeKm(coords);
  const out = [];
  const a = interpAtKm(coords, cum, dx0);
  if (a) out.push(a);
  for (let i = 0; i < coords.length; i++) {
    if (cum[i] > dx0 + 1e-9 && cum[i] < dx1 - 1e-9) out.push(coords[i].slice());
  }
  const b = interpAtKm(coords, cum, dx1);
  if (b) out.push(b);
  return out.length >= 2 ? out : [];
}

// 单调三次 Hermite（Fritsch–Carlson）平滑曲线 → SVG path d。
// 用于海拔剖面：折线改平滑曲线且**不过冲**（不凭空造峰/谷）。pts=[[x,y],...]。
export function smoothPathD(pts) {
  const n = pts.length;
  const fmt = (v) => (Math.round(v * 10) / 10).toString();
  if (n === 0) return "";
  if (n === 1) return `M ${fmt(pts[0][0])} ${fmt(pts[0][1])}`;
  const dx = [];
  const dy = [];
  const m = [];
  for (let i = 0; i < n - 1; i++) {
    dx[i] = pts[i + 1][0] - pts[i][0];
    dy[i] = pts[i + 1][1] - pts[i][1];
    m[i] = dx[i] === 0 ? 0 : dy[i] / dx[i];
  }
  const t = new Array(n);
  t[0] = m[0];
  t[n - 1] = m[n - 2];
  for (let i = 1; i < n - 1; i++) {
    if (m[i - 1] * m[i] <= 0) t[i] = 0;
    else {
      const w1 = 2 * dx[i] + dx[i - 1];
      const w2 = dx[i] + 2 * dx[i - 1];
      t[i] = (w1 + w2) / (w1 / m[i - 1] + w2 / m[i]);
    }
  }
  let d = `M ${fmt(pts[0][0])} ${fmt(pts[0][1])}`;
  for (let i = 0; i < n - 1; i++) {
    const c1x = pts[i][0] + dx[i] / 3;
    const c1y = pts[i][1] + (t[i] * dx[i]) / 3;
    const c2x = pts[i + 1][0] - dx[i] / 3;
    const c2y = pts[i + 1][1] - (t[i + 1] * dx[i]) / 3;
    d += ` C ${fmt(c1x)} ${fmt(c1y)} ${fmt(c2x)} ${fmt(c2y)} ${fmt(pts[i + 1][0])} ${fmt(pts[i + 1][1])}`;
  }
  return d;
}

// 多条候选线路 → 逐条切成「共用段 / 独有段」连续片段，供地图按 相同/不同 着色。
// 判定：某顶点坐标在 >=2 条候选中出现 → 共用(true)；否则独有(false)。坐标按 ~6 位小数归一。
// 入参：GeoJSON LineString 数组（[{type,coordinates}] 或直接 coordinates 数组均可）。
// 返回：与入参等长的数组，每项为该线与坐标等长的片段列表 [{shared, coords}]（相邻片段共享端点，不断线）。
export function splitCandidatesByCommon(candidateLines) {
  const key = (c) => `${Number(c[0]).toFixed(6)},${Number(c[1]).toFixed(6)}`;
  const lines = (candidateLines || []).map((l) => (l && l.coordinates) || l || []);
  const threshold = lines.length >= 2 ? 2 : 1; // 单条候选无"差异"概念 → 全按共用
  const count = new Map();
  for (const coords of lines) {
    const seen = new Set();
    for (const c of coords) {
      const k = key(c);
      if (seen.has(k)) continue;
      seen.add(k);
      count.set(k, (count.get(k) || 0) + 1);
    }
  }
  return lines.map((coords) => {
    const runs = [];
    for (const c of coords) {
      const shared = (count.get(key(c)) || 0) >= threshold;
      const last = runs[runs.length - 1];
      if (last && last.shared === shared) last.coords.push(c);
      else runs.push({ shared, coords: [c] });
    }
    // 相邻片段衔接：下一段补上一段末点，避免着色时断线。
    for (let i = 1; i < runs.length; i++) {
      runs[i].coords.unshift(runs[i - 1].coords[runs[i - 1].coords.length - 1]);
    }
    return runs;
  });
}

// ---- 底图覆盖：0.5° 网格 + 并集相交（与后端 tilebuild.grid_cell/cells_of_bbox 语义一致）----

export const TILE_GRID_DEG = 0.5;

// 归一 bbox：接受 MapLibre LngLatBounds 形状 {south,west,north,east} 或数组 [s,w,n,e]
function _bbox4(b) {
  if (!b) return null;
  if (Array.isArray(b)) return [Number(b[0]), Number(b[1]), Number(b[2]), Number(b[3])];
  if (typeof b.getSouth === "function") {
    return [b.getSouth(), b.getWest(), b.getNorth(), b.getEast()];
  }
  return [Number(b.south), Number(b.west), Number(b.north), Number(b.east)];
}

// bbox 覆盖到的全部 0.5° 网格格键（西南角，如 "30.5_103.5"）——与后端同一套键，供补切请求用。
export function gridCellsOf(bounds) {
  const b = _bbox4(bounds);
  if (!b) return [];
  const [s, w, n, e] = b;
  const i0 = Math.floor(s / TILE_GRID_DEG);
  const i1 = Math.floor(n / TILE_GRID_DEG);
  const j0 = Math.floor(w / TILE_GRID_DEG);
  const j1 = Math.floor(e / TILE_GRID_DEG);
  const out = [];
  for (let i = i0; i <= i1; i++) {
    for (let j = j0; j <= j1; j++) {
      out.push(`${(i * TILE_GRID_DEG).toFixed(1)}_${(j * TILE_GRID_DEG).toFixed(1)}`);
    }
  }
  return out;
}

// 视口/路线 bbox 是否与并集 bounds [s,w,n,e] 相交（闭区间）。
export function boundsOverlapUnion(bounds, unionBounds) {
  const b = _bbox4(bounds);
  if (!b || !unionBounds) return false;
  const [s, w, n, e] = b;
  const [us, uw, un, ue] = unionBounds;
  return !(s > un || n < us || w > ue || e < uw);
}

// 视口/路线 bbox 是否**完全落在**并集内（完全覆盖 → 无需补切）。
export function boundsWithinUnion(bounds, unionBounds) {
  const b = _bbox4(bounds);
  if (!b || !unionBounds) return false;
  const [s, w, n, e] = b;
  const [us, uw, un, ue] = unionBounds;
  return s >= us && w >= uw && n <= un && e <= ue;
}

// 与 bounds 相交的 region 里，最大的 maxzoom（无相交 region → -1）。
// coverage.regions 每条形如 {bbox:[s,w,n,e], maxzoom}（见 /api/tiles/coverage）。
export function coveredMaxzoom(regions, bounds) {
  const b = _bbox4(bounds);
  if (!b || !Array.isArray(regions) || !regions.length) return -1;
  const [s, w, n, e] = b;
  let mz = -1;
  for (const r of regions) {
    const rb = _bbox4(r && r.bbox);
    if (!rb) continue;
    const [rs, rw, rn, re] = rb;
    if (s > rn || n < rs || w > re || e < rw) continue; // 不相交
    const rmax = r && typeof r.maxzoom === "number" ? r.maxzoom : -1;
    if (rmax > mz) mz = rmax;
  }
  return mz;
}

// 视口是否已被"并集 + zoom"覆盖：空间落在并集内，且当前 zoom ≤ 该处已切到的 maxzoom。
// → 覆盖则无需补切；框内但 zoom 超过已切档（如框内 z15 但只切到 z14）仍需补切。
export function tilesCovered(bounds, zoom, coverage) {
  if (!coverage) return false;
  if (!boundsWithinUnion(bounds, coverage.bounds)) return false;
  const mz = coveredMaxzoom(coverage.regions || [], bounds);
  return mz >= 0 && Number(zoom) <= mz;
}

// ---- 记住上次选中的城市（仅路书编辑器；看板不参与） ----
// 简化版：只记**城市**（名 + 中心坐标），重进编辑器时把地图中心放到该城市，
// 不恢复上次平移/缩放后的镜头——实现更简单，也符合"用城市中心地图"的预期。

export const DEFAULT_CITY = "北京";
export const DEFAULT_CITY_CENTER = { lng: 116.4, lat: 39.9 };

// 首次（无记录）默认城市：首都北京。
export function defaultLastCity() {
  return { name: DEFAULT_CITY, lng: DEFAULT_CITY_CENTER.lng, lat: DEFAULT_CITY_CENTER.lat };
}

// localStorage JSON → {name, lng, lat}；缺失/损坏/名或坐标非法 → null（调用方回默认）。
export function parseLastCity(raw) {
  if (!raw) return null;
  let o;
  try {
    o = typeof raw === "string" ? JSON.parse(raw) : raw;
  } catch (_e) {
    return null;
  }
  const name = typeof (o && o.name) === "string" ? o.name.trim() : "";
  const lng = Number(o && o.lng);
  const lat = Number(o && o.lat);
  if (!name || !Number.isFinite(lng) || !Number.isFinite(lat)) return null;
  return { name, lng, lat };
}

// 一条线的坐标 [[lng,lat],...] → bbox [south,west,north,east]；点不足 2 或无有效点 → null。
// 供 DEM 预取（POST /api/dem/prefetch 的 bbox）复用。
export function bboxOfLine(coords) {
  if (!Array.isArray(coords) || coords.length < 2) return null;
  let s = Infinity, w = Infinity, n = -Infinity, e = -Infinity;
  for (const c of coords) {
    if (!Array.isArray(c) || c.length < 2) continue;
    const lng = Number(c[0]), lat = Number(c[1]);
    if (!Number.isFinite(lng) || !Number.isFinite(lat)) continue;
    if (lat < s) s = lat;
    if (lat > n) n = lat;
    if (lng < w) w = lng;
    if (lng > e) e = lng;
  }
  if (!Number.isFinite(s)) return null;
  return [s, w, n, e];
}

// 质量评分星级：n(1..5) → 实心/空心星串；非数 → ""。
// 越高越推荐，实心星从左往右填。纯函数，供 app.js 与测试复用。
export function starsToHtml(n) {
  if (n === null || n === undefined || n === "") return "";
  const k = Math.round(Number(n));
  if (!Number.isFinite(k)) return "";
  const full = Math.max(0, Math.min(5, k));
  return "★".repeat(full) + "☆".repeat(5 - full);
}
