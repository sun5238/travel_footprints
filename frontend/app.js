import * as maplibregl from "/vendor/maplibre/maplibre-gl.mjs";
import {
  countPending,
  filterPlaces,
  filterVisits,
  fmtDate as tfFmtDate,
  groupMediaByVisit,
  indexPlaces,
  labelStatsWithIcon,
  pendingMedia,
  stars as tfStars,
  yearsFromVisits,
} from "/logic.js";
import {
  bboxOfLine,
  defaultLastCity,
  emptyEditorState,
  editorReducer,
  filterRoutebooks,
  gridCellsOf,
  keepCandidateIdx,
  loopCenterBaseVisible,
  loopPlanGate,
  modeLabel as rbModeLabel,
  orderLandmarksAlongRoute,
  parseLastCity,
  pointsToPayload,
  renderElevSvg,
  shouldRefreshPointName,
  sliceLineByKm,
  splitCandidatesByCommon,
  starsToHtml,
  suggestRoutebookName,
  thumbSvgHtml,
  tilesCovered,
} from "/logic_routebook.js";
import { makeBaseStyle, LOCAL_VECTOR_LAYERS } from "/mapstyle.js";

// 注册 pmtiles 协议：让 MapLibre 能直读本地 /tiles/region.pmtiles 离线底图（§7.2 产物 2）。
// pmtiles.js（vendor IIFE）已由 index.html 在本 module 之前同步加载并挂全局 window.pmtiles。
if (typeof window !== "undefined" && window.pmtiles && typeof maplibregl.addProtocol === "function") {
  const proto = new window.pmtiles.Protocol();
  maplibregl.addProtocol("pmtiles", proto.tile);
}


// 在"本地矢量底图"与"在线 OSM 栅格"间切换：show=true 显示本地矢量、遮掉在线栅格；
// show=false 显示在线栅格、隐藏本地矢量（避免"叠画"——同一道路画两遍的分裂感）。
// 默认本地矢量（样式 layout 已设）；仅用户点「底图·在线」按钮才切栅格。
function setLocalBase(map, showLocal) {
  if (!map) return;
  try {
    for (const id of LOCAL_VECTOR_LAYERS) {
      if (map.getLayer(id)) map.setLayoutProperty(id, "visibility", showLocal ? "visible" : "none");
    }
    if (map.getLayer("base-online")) {
      map.setLayoutProperty("base-online", "visibility", showLocal ? "none" : "visible");
    }
  } catch (_e) {
    // 图层未就绪/样式中途更替 → 静默
  }
}

const { createApp, ref, reactive, computed, onMounted, watch, nextTick } = Vue;

async function api(path, options = {}) {
  const res = await fetch("/api" + path, options);
  if (!res.ok) {
    let detail = res.statusText;
    try {
      detail = (await res.json()).detail || detail;
    } catch (_e) {
      /* 保留 statusText */
    }
    throw new Error(detail);
  }
  return res;
}

const ICON_TRASH =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M3 6h18M8 6V4h8v2m1 0v14H7V6"/><path d="M10 11v6M14 11v6"/></svg>';
const ICON_DOWNLOAD =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 3v12m0 0l-4-4m4 4l4-4M4 21h16"/></svg>';
const ICON_UPLOAD =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 21V9m0 0l-4 4m4-4l4 4M4 3h16"/></svg>';
const ICON_BOARD =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1"/><rect x="14" y="3" width="7" height="7" rx="1"/><rect x="3" y="14" width="7" height="7" rx="1"/><rect x="14" y="14" width="7" height="7" rx="1"/></svg>';
const ICON_GEAR =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 00.3 1.9l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.9-.3 1.7 1.7 0 00-1 1.5V21a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1-1.6 1.7 1.7 0 00-1.9.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.3-1.9 1.7 1.7 0 00-1.5-1H3a2 2 0 110-4h.1a1.7 1.7 0 001.6-1 1.7 1.7 0 00-.3-1.9l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.9.3h.1a1.7 1.7 0 001-1.5V3a2 2 0 114 0v.1a1.7 1.7 0 001 1.5h.1a1.7 1.7 0 001.9-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.3 1.9v.1a1.7 1.7 0 001.5 1H21a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z"/></svg>';
const KIND_LABEL = { scene: "景点", shop: "店铺", landmark: "地标" };
// 路书停靠类型中文（与编辑器里的 stop_type 下拉逐字一致）。
const RB_STOP_LABELS = { charging: "充电", fuel: "加油", scene: "景点", lodging: "食宿" };

// M2 活动标签静态目录（草案 §6.1，前端打包，非数据库表）；新标签走目录扩充 + 自由输入
const LABEL_ICONS = {
  爬山: "🏔",
  徒步: "🥾",
  骑行: "🚴",
  露营: "⛺",
  漂流: "🚣",
  越野跑: "🏃",
  滑雪: "🎿",
  溯溪: "💧",
  古镇: "🏘",
  美食: "🍜",
  古迹: "🏛",
  海滩: "🏖",
  雪山: "❄",
  演出: "🎭",
  城市漫游: "🚶",
};

createApp({
  setup() {
    const view = ref("board");
    const appLoading = ref(true);
    const tab = ref("timeline");
    // 深色模式（手动切换并持久化；默认跟随系统）
    const theme = ref(
      window.localStorage.getItem("tf-theme") ||
        (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light")
    );
    watch(theme, (v) => {
      document.documentElement.dataset.theme = v === "dark" ? "dark" : "light";
      window.localStorage.setItem("tf-theme", v);
    }, { immediate: true });
    // 轻量文案（zh/en 顶栏与主按钮）
    const TEXTS = {
      zh: { board: "看板", routes: "路书", settings: "设置", dark: "暗色", light: "亮色",
            save: "保存", recalc: "规划", exportGpx: "导出 GPX", exportZip: "导出 zip",
            genAlternatives: "生成备选", adoptCandidate: "采用" },
      en: { board: "Board", routes: "Routes", settings: "Settings", dark: "Dark", light: "Light",
            save: "Save", recalc: "Plan", exportGpx: "Export GPX", exportZip: "Export zip",
            genAlternatives: "Alternatives", adoptCandidate: "Use" },
    };
    const lang = ref(window.localStorage.getItem("tf-lang") || "zh");
    const t = (k) => ((TEXTS[lang.value] || TEXTS.zh)[k] ?? k);
    watch(lang, (v) => window.localStorage.setItem("tf-lang", v));
    const dashboard = ref({ stats: {}, lit_cities: [], recent_trips: [] });
    const cities = ref([]);
    const places = ref([]);
    const visits = ref([]);
    const mediaList = ref([]);
    const selectedCityId = ref(null);
    const selectedPlaceId = ref(null);
    const toastMsg = ref("");

    const filters = reactive({ year: "", cityId: "", kind: "", hasMedia: false, q: "" });
    const filtersOpen = ref(true); // 窄屏过滤面板折叠
    const addCityName = ref("");
    const addPlaceName = ref("");
    const addPlaceKind = ref("scene");
    const visitForm = reactive({ date: "", rating: 5, review: "" });
    const pickedFiles = ref([]);
    const busy = ref(false);

    let map = null;
    const citiesSourceId = "cities";
    const placesSourceId = "places";

    const placeById = computed(() => indexPlaces(places.value));
    const mediaByVisit = computed(() => groupMediaByVisit(mediaList.value));
    const placeOfVisit = (v) => placeById.value.get(v.place_id);
    const years = computed(() => yearsFromVisits(visits.value));
    const pendingCount = computed(() => countPending(mediaList.value));
    const labelCards = computed(() =>
      labelStatsWithIcon((dashboard.value.stats && dashboard.value.stats.label_stats) || [], LABEL_ICONS)
    );

    const filteredVisits = computed(() =>
      filterVisits({ visits: visits.value, places: places.value, media: mediaList.value, filters })
    );
    // 时间轴按日分组（v.at.local 前 10 位 YYYY-MM-DD）
    const visitsByDay = computed(() => {
      const order = [];
      const map = new Map();
      for (const v of filteredVisits.value) {
        const date = (((v.at || {}).local) || "").slice(0, 10) || "未标注日期";
        if (!map.has(date)) {
          map.set(date, []);
          order.push(date);
        }
        map.get(date).push(v);
      }
      return order.map((date) => ({ date, items: map.get(date) }));
    });
    // 时间轴懒渲染：先 60 条，滚动近底再分批
    const tlLimit = ref(60);
    const visitsByDayLimited = computed(() => {
      const flat = [];
      for (const g of visitsByDay.value) for (const v of g.items) flat.push(v);
      const cut = flat.slice(0, tlLimit.value);
      const order = [], map = new Map();
      for (const v of cut) {
        const date = (((v.at || {}).local) || "").slice(0, 10) || "未标注日期";
        if (!map.has(date)) { map.set(date, []); order.push(date); }
        map.get(date).push(v);
      }
      return order.map((date) => ({ date, items: map.get(date) }));
    });
    function onTimelineScroll(e) {
      const el = e.target;
      if (el.scrollTop + el.clientHeight >= el.scrollHeight - 60) tlLimit.value += 60;
    }

    const filteredPlaces = computed(() =>
      filterPlaces({ places: places.value, visits: visits.value, media: mediaList.value, filters })
    );

    const selectedPlace = computed(() =>
      selectedPlaceId.value != null ? placeById.value.get(selectedPlaceId.value) : null
    );

    const selectedPlaceVisits = computed(() =>
      visits.value
        .filter((v) => v.place_id === selectedPlaceId.value)
        .sort((a, b) => ((a.at && a.at.epoch) || 0) - ((b.at && b.at.epoch) || 0))
    );

    const selectedCityVisits = computed(() =>
      visits.value.filter(
        (v) => selectedCityId.value != null && placeOfVisit(v) && placeOfVisit(v).city_id === selectedCityId.value
      )
    );

    function toast(msg) {
      toastMsg.value = msg;
      setTimeout(() => (toastMsg.value = ""), 2600);
    }

    async function loadAll() {
      appLoading.value = true;
      try {
        dashboard.value = await (await api("/dashboard")).json();
        cities.value = await (await api("/cities")).json();
        visits.value = await (await api("/visits")).json();
        mediaList.value = await (await api("/media")).json();
        await loadPlaces();
      } catch (e) {
        toast(String(e.message || e));
      } finally {
        appLoading.value = false;
      }
    }

    // 城市列表加载后刷新地图右上"切换城市"下拉选项。map 未就绪时控件还未建，
    // ensureMap 建图时会用当时的 cities 重建选项，故此处仅在有控件时刷新。
    watch(cities, () => {
      if (cityFlyControl) cityFlyControl.refresh();
    });

    async function loadPlaces() {
      const params = new URLSearchParams({ lit: "1" });
      if (selectedCityId.value != null) params.set("city_id", String(selectedCityId.value));
      places.value = await (await api("/places?" + params.toString())).json();
      if (selectedPlaceId.value != null && !places.value.some((p) => p.id === selectedPlaceId.value)) {
        selectedPlaceId.value = null;
      }
    }

    // 路书编辑器：拉当前所选城市的*全部*地点（带坐标）作地名匹配池。不带 lit=1。
    async function loadRbCityPlaces(cityId) {
      const params = new URLSearchParams();
      if (cityId != null) params.set("city_id", String(cityId));
      const list = await (await api("/places?" + params.toString())).json();
      const rbPlaces = list
        .filter((p) => p.lat != null && p.lng != null)
        .map((p) => ({ id: p.id, name: p.name, lat: p.lat, lng: p.lng, kind: p.kind, cityId: p.city_id }));
      // cities 始终全量（城市名作端点候选）
      const rbCities = (cities.value || [])
        .filter((c) => c.lat != null && c.lng != null)
        .map((c) => ({ id: c.id, name: c.name, lat: c.lat, lng: c.lng }));
      rbSet({ type: "setRbPlaces", rbPlaces, rbCities });
      return rbPlaces;
    }

    // 把 rbEditor.cityId 设到指定城市，并刷新地点池 + 让地图 flyTo + 同步控件显示城市名。
    // cityId=null → 拉全量地点池（默认跨城匹配，不设城市作用域）。
    async function rbSelectCity(cityId, opts = {}) {
      rbSet({ type: "setEditorCity", auto: !!opts.auto, cityId, rbPlaces: [], rbCities: (cities.value || []).filter((c) => c.lat != null && c.lng != null).map((c) => ({ id: c.id, name: c.name, lat: c.lat, lng: c.lng })) });
      await loadRbCityPlaces(cityId); // null → 全量
      if (cityId != null) {
        const cc = (cities.value || []).find((x) => x.id === cityId);
        if (cc) {
          if (rbCityFlyControl) rbCityFlyControl.setCity(cc.name);
          lastCity.value = { name: cc.name, lng: cc.lng, lat: cc.lat }; // 记住城市（下次进编辑器居中）
          if (rbMap) rbMap.flyTo({ center: [cc.lng, cc.lat], zoom: 9, duration: 600 });
          ensureRegionForCity(cc); // 切城市 → 确保区域路网产物就绪（PBF 优先/Overpass 降级）
        }
      }
    }

    // 切城市取数：POST /regions/ensure 建任务 → 轮询进度；完成后后端已切 region_id。
    // 失败仅提示、不阻塞规划（后端 region_id 保持默认区域）。
    async function ensureRegionForCity(c) {
      if (!c || c.lat == null || c.lng == null) return;
      let resp;
      try {
        resp = await (await api("/regions/ensure", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ city: { name: c.name, lat: c.lat, lng: c.lng } }),
        })).json();
      } catch (e) {
        rbRegionStatus.value = "";
        toast(String(e.message || e));
        return;
      }
      const jobId = resp.job_id;
      rbRegionStatus.value = "区域数据准备中…";
      for (let i = 0; i < 150; i++) {
        await new Promise((r) => setTimeout(r, 1000));
        let st;
        try { st = await (await api(`/regions/ensure/${jobId}`)).json(); }
        catch (_e) { continue; }
        if (st.state === "done") {
          // 只备底图；路网图在规划时按需在内存构建（不预建、不落盘）。
          let extra = "";
          if (st.tiles_ready) extra = " · 底图就绪";
          else if (st.tiles_error) extra = " · 底图不可用";
          rbRegionStatus.value = `区域就绪${extra}`;
          if (st.tiles_error) toast(st.tiles_error);
          // 选城市已把该城覆盖的格一次切齐 → 刷新覆盖并强刷可见瓦片
          await loadCoverage();
          refreshRbTiles();
          return;
        }
        if (st.state === "failed") {
          const msg = st.message || "";
          rbRegionStatus.value = `区域数据不可用：${msg}`;
          // 缺本地 PBF → 统一引导去设置手动下载（不自动联网下载）
          toast(/PBF/i.test(msg) ? "本地无该区域 PBF，请在「设置 → 离线地图数据」下载" : (msg || "区域数据不可用"));
          return;
        }
        rbRegionStatus.value = st.message || "区域数据准备中…";
      }
      rbRegionStatus.value = "区域数据准备超时";
    }

    // 切换城市视角控件（需求 1）：combobox —— 收起态显示当前城市名，点击展开输入目标城市。
    // 看板与路书地图共用本类；默认首都北京，构造后可 setCity(name) 外部更新当前城市。
    let cityFlyControl = null;
    let rbCityFlyControl = null;

    // 输入城市名 → 在线 geocode 首个结果 flyTo。失败返回 null（UI 静默）。
    async function cityFlySearch(q, map) {
      const name = (q || "").trim();
      if (!name) return null;
      try {
        const res = await (await api(`/geocode?q=${encodeURIComponent(name)}`)).json();
        if (res && res.length) {
          const first = res[0];
          map.flyTo({ center: [first.lng, first.lat], zoom: 9, duration: 600 });
          return first;
        }
      } catch (_e) {
        /* 在线失败 → 静默 */
      }
      return null;
    }

    class CityFlyControl {
      constructor(opts = {}) {
        this._getMap = opts.getMap || (() => null);
        this._onAll = opts.onAll || (() => {});
        this._onPick = opts.onPick || ((q, map) => cityFlySearch(q, map));
        this._defaultCity = opts.defaultCity || "北京";
        this._current = this._defaultCity;
      }
      onAdd() {
        const el = document.createElement("div");
        el.className = "maplibregl-ctrl maplibregl-ctrl-group city-fly-ctrl";
        // 收起态：当前城市按钮
        const curBtn = document.createElement("button");
        curBtn.className = "city-fly-current";
        curBtn.title = "点击切换城市视角";
        curBtn.textContent = `${this._current} ▾`;
        // 展开态：输入 + 切换
        const panel = document.createElement("div");
        panel.className = "city-fly-panel";
        panel.style.display = "none";
        const inp = document.createElement("input");
        inp.type = "text";
        inp.placeholder = "输入目标城市";
        const goBtn = document.createElement("button");
        goBtn.textContent = "切换";
        const hide = () => { panel.style.display = "none"; };
        const show = () => { panel.style.display = "flex"; inp.value = ""; inp.focus(); };
        const fire = () => {
          const m = this._getMap();
          if (!m) return;
          const q = (inp.value || "").trim();
          if (!q) {
            this._onAll();
            this.setCity(this._defaultCity);
            hide();
            return;
          }
          this._onPick(q, m).then((hit) => {
            if (hit) {
              this.setCity(hit.name || q);
              hide();
            }
          });
        };
        curBtn.addEventListener("click", () => {
          if (panel.style.display === "none") show(); else hide();
        });
        goBtn.addEventListener("click", fire);
        inp.addEventListener("keydown", (e) => { if (e.key === "Enter") fire(); });
        // 点击控件外收起
        document.addEventListener("click", (e) => { if (!el.contains(e.target)) hide(); });
        panel.appendChild(inp);
        panel.appendChild(goBtn);
        el.appendChild(curBtn);
        el.appendChild(panel);
        this._el = el;
        this._curBtn = curBtn;
        this._inp = inp;
        this._panel = panel;
        return el;
      }
      setCity(name) {
        this._current = (name || this._defaultCity).trim() || this._defaultCity;
        if (this._curBtn) this._curBtn.textContent = `${this._current} ▾`;
      }
      onRemove() {
        if (this._el && this._el.parentNode) this._el.parentNode.removeChild(this._el);
        this._el = null;
        this._curBtn = null;
        this._inp = null;
      }
      refresh() {
        // 保留接口兼容（无下拉了）
      }
    }

    // 3D 地形（含山影）：**一个开关**同时开「2D 山影 hillshade」+「3D 地形网格 setTerrain」。
    // 只抬高度不打光看不出"是山"（用户反馈），故合并。DEM 源 dem3d 在共享 style（mapstyle.js）
    // 声明——后端惰性代理 + 有界 LRU 缓存，全球可用、走过即离线。
    const terrain3dOnCache = new Map(); // map → bool
    const DEM3D_MIN_CAMERA_ZOOM = 8; // 相机低于此值：山影与 3D 一并关（防低缩放拉整屏 DEM 瓦片）
    const TERRAIN3D_EXAGGERATION = 1.5; // 垂直放大（运行期，无 hillshade 那种 [0,1] 上限）
    const TERRAIN3D_MAX_ZOOM = 13; // 仅开 3D 时的放大上限（2D 底图不受限）
    const TERRAIN3D_PITCH = 60; // 开启时默认俯角（45–65 之间起伏最易读）
    function terrainZoomOk(map) {
      return map.getZoom() >= DEM3D_MIN_CAMERA_ZOOM;
    }
    function ensureTerrainLayers(map) {
      if (!map.getSource("dem3d")) return; // 共享 style 应已声明
      const before = ["osm-building", "osm-road-motorway-casing"].find((id) => map.getLayer(id));
      if (!map.getLayer("t-hillshade")) {
        map.addLayer(
          {
            id: "t-hillshade", type: "hillshade", source: "dem3d",
            layout: { visibility: "none" },
            paint: {
              // hillshade-exaggeration 上限是 1（>1 会让整份 style 校验失败 → 地图空白）。
              // 源是 raw，山体感靠多光源；真正的垂直放大走 3D 的 terrain.exaggeration。
              "hillshade-exaggeration": 1.0,
              "hillshade-method": "multidirectional",
              "hillshade-shadow-color": "rgba(20,16,12,0.62)",
              "hillshade-highlight-color": "rgba(255,255,255,0.68)",
              "hillshade-accent-color": "rgba(20,16,12,0.3)",
            },
          },
          before,
        );
      }
    }
    // 依「开关状态 + 当前缩放」刷新山影可见性 + 地形网格（缩放守卫的唯一入口）。
    function refreshTerrain(map, on) {
      const ok = on && terrainZoomOk(map);
      if (map.getLayer("t-hillshade")) {
        map.setLayoutProperty("t-hillshade", "visibility", ok ? "visible" : "none");
      }
      if (!map.getSource("dem3d")) return;
      if (ok) map.setTerrain({ source: "dem3d", exaggeration: TERRAIN3D_EXAGGERATION });
      else map.setTerrain(null); // 关掉或缩太小 → 不取地形瓦片
    }
    class Terrain3DToggle {
      constructor(map) {
        this._map = map;
        this._on = false;
        this._el = null;
        this._btn = null;
        this._origMaxZoom = null;
        this._onZoom = null;
      }
      onAdd() {
        const el = document.createElement("div");
        el.className = "maplibregl-ctrl maplibregl-ctrl-group";
        const btn = document.createElement("button");
        btn.type = "button";
        btn.title = "3D 地形";
        btn.style.cssText = "width:34px;height:30px;display:block;padding:4px;cursor:pointer;border:0;background:#fff;font:bold 11px/1 ui-monospace,monospace;color:#333;";
        btn.textContent = "3D";
        el.appendChild(btn);
        btn.addEventListener("click", () => this.toggle());
        this._el = el;
        this._btn = btn;
        return el;
      }
      onRemove() {
        this._detachZoom();
        if (this._el && this._el.parentNode) this._el.parentNode.removeChild(this._el);
        this._el = null;
        this._btn = null;
      }
      _detachZoom() {
        if (this._onZoom) {
          this._map.off("zoom", this._onZoom);
          this._onZoom = null;
        }
      }
      toggle() {
        const on = !this._on;
        this._on = on;
        const map = this._map;
        terrain3dOnCache.set(map, on);
        if (on) {
          ensureTerrainLayers(map); // 合并：开 3D 一并上山影
          // 仅 3D 时限制放大上限；关时还原（2D 底图照旧能放到街道级）。
          this._origMaxZoom = map.getMaxZoom();
          map.setMaxZoom(TERRAIN3D_MAX_ZOOM);
          refreshTerrain(map, true);
          if (terrainZoomOk(map)) map.easeTo({ pitch: TERRAIN3D_PITCH, duration: 600 });
          if (!this._onZoom) {
            this._onZoom = () => refreshTerrain(map, this._on); // 缩到 <8 自动关、回到 ≥8 自动开
            map.on("zoom", this._onZoom);
          }
        } else {
          this._detachZoom();
          refreshTerrain(map, false);
          map.easeTo({ pitch: 0, duration: 400 });
          if (this._origMaxZoom != null) {
            map.setMaxZoom(this._origMaxZoom);
            this._origMaxZoom = null;
          }
        }
        this._btn.style.background = on ? "#cbe4ff" : "#fff";
        this._btn.title = on ? "关闭 3D 地形" : "3D 地形";
      }
    }

    // 路线按坡度着色（只作用于规划出的路线）：调后端本地 DEM 拿每段坡度%，路线线按
    // 绿(缓)→黄→橙→红(陡) 着色。坡度为 null 的小段不画。开启时隐藏按 kind 着色的 rb-route。
    const SLOPE_COLOR = [
      "interpolate", ["linear"], ["abs", ["get", "grade"]],
      1, "#22c55e", 4, "#eab308", 7, "#f97316", 11, "#dc2626",
    ];
    let rbSlopeOn = false;
    function rbRouteLineString() {
      const segs = rbSegmentsOf(rbEditor.value);
      const coords = [];
      for (const sg of segs) for (const c of sg.coords) coords.push(c);
      return coords.length >= 2 ? { type: "LineString", coordinates: coords } : null;
    }
    async function applyRouteSlope(map, line) {
      let features = [];
      try {
        const r = await fetch("/api/planner/route-slope", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ line }),
        });
        if (r.ok) {
          const data = await r.json();
          features = (data.segments || [])
            .filter((s) => s.grade != null)
            .map((s) => ({
              type: "Feature",
              geometry: { type: "LineString", coordinates: s.coords },
              properties: { grade: s.grade },
            }));
        }
      } catch (_e) { /* 静默：无 DEM 时不画坡度 */ }
      const fc = { type: "FeatureCollection", features };
      if (map.getSource("rb-slope")) map.getSource("rb-slope").setData(fc);
      else {
        map.addSource("rb-slope", { type: "geojson", data: fc });
        map.addLayer({
          id: "rb-slope-layer", type: "line", source: "rb-slope",
          layout: { "line-cap": "round", "line-join": "round" },
          paint: { "line-color": SLOPE_COLOR, "line-width": 4, "line-opacity": 0.95 },
        });
      }
    }
    function setSlopeLegend(map, on) {
      let el = map.getContainer().querySelector(".slope-legend");
      if (on && !el) {
        el = document.createElement("div");
        el.className = "slope-legend";
        el.style.cssText = "position:absolute;right:12px;bottom:12px;z-index:5;background:rgba(255,255,255,.94);border-radius:8px;padding:7px 10px;font:11px/1.4 -apple-system,'PingFang SC',sans-serif;box-shadow:0 1px 6px rgba(0,0,0,.2);color:#333";
        el.innerHTML =
          '<div style="font-weight:600;margin-bottom:3px">路线坡度</div>' +
          '<div style="display:flex;align-items:center;gap:6px">' +
          '<span style="width:64px;height:8px;border-radius:4px;background:linear-gradient(to right,#22c55e,#eab308,#f97316,#dc2626)"></span>' +
          "<span>缓 → 陡 (%)</span></div>";
        map.getContainer().appendChild(el);
      }
      if (el) el.style.display = on ? "block" : "none";
    }
    class SlopeToggle {
      constructor(map, getLine) {
        this._map = map;
        this._getLine = getLine;
        this._on = false;
        this._el = null;
        this._btn = null;
      }
      onAdd() {
        const el = document.createElement("div");
        el.className = "maplibregl-ctrl maplibregl-ctrl-group";
        const btn = document.createElement("button");
        btn.type = "button";
        btn.title = "路线按坡度着色";
        btn.style.cssText = "width:34px;height:30px;display:block;padding:4px;cursor:pointer;border:0;background:#fff;font:bold 11px/1 ui-monospace,monospace;color:#333;";
        btn.textContent = "坡度";
        el.appendChild(btn);
        btn.addEventListener("click", () => this.toggle());
        this._el = el;
        this._btn = btn;
        return el;
      }
      onRemove() {
        if (this._el && this._el.parentNode) this._el.parentNode.removeChild(this._el);
        this._el = null;
        this._btn = null;
      }
      async toggle() {
        this._on = !this._on;
        rbSlopeOn = this._on;
        const map = this._map;
        if (this._on) {
          const line = this._getLine();
          if (line) await applyRouteSlope(map, line);
        }
        if (map.getLayer("rb-slope-layer")) {
          map.setLayoutProperty("rb-slope-layer", "visibility", this._on ? "visible" : "none");
        }
        if (map.getLayer("rb-route")) {
          map.setLayoutProperty("rb-route", "visibility", this._on ? "none" : "visible");
        }
        setSlopeLegend(map, this._on);
        this._btn.style.background = this._on ? "#cbe4ff" : "#fff";
      }
    }

    function ensureMap() {
      if (map) return;
      map = new maplibregl.Map({
        container: "map",
        center: [104.06, 30.67],
        zoom: 3.6,
        maxPitch: 85,
        style: makeBaseStyle("bg"),
      });
      // 首页地图 = 全球足迹概览：默认在线 OSM 栅格（本地切片仅覆盖成都框，global 视图大部无切片）；
      // 路书编辑器地图保持本地矢量默认（见 ensureRbMap）。
      map.on("load", () => setLocalBase(map, false));
      map.addControl(new maplibregl.NavigationControl({ showCompass: true, visualizePitch: true }), "top-left");
      map.addControl(new Terrain3DToggle(map), "top-left");
      cityFlyControl = new CityFlyControl({
        getMap: () => map,
        onAll: () => syncMapSources(),
      });
      map.addControl(cityFlyControl, "top-right");
      map.on("click", (e) => {
        const features = map.queryRenderedFeatures(e.point, { layers: ["city-glow", "place-dot"] });
        if (features.length) {
          const p = features[0].properties;
          if (p.role === "city") selectCityById(Number(p.id));
          else selectPlaceById(Number(p.id));
        }
      });
      map.on("mousemove", (e) => {
        const features = map.queryRenderedFeatures(e.point, { layers: ["city-glow", "place-dot"] });
        map.getCanvas().style.cursor = features.length ? "pointer" : "";
      });
    }

    function syncMapSources() {
      ensureMap();
      const litCities = dashboard.value.lit_cities || [];
      const cityFeatures = litCities
        .filter((c) => c.lat != null && c.lng != null)
        .map((c) => ({
          type: "Feature",
          properties: { id: c.id, name: c.name, visit_count: c.visit_count, role: "city" },
          geometry: { type: "Point", coordinates: [c.lng, c.lat] },
        }));
      const placeFeatures = filteredPlaces.value
        .filter((p) => p.lat != null && p.lng != null)
        .map((p) => ({
          type: "Feature",
          properties: { id: p.id, name: p.name, kind: p.kind, role: "place" },
          geometry: { type: "Point", coordinates: [p.lng, p.lat] },
        }));

      const setSource = (id, data) => {
        if (map.getSource(id)) map.getSource(id).setData(data);
        else {
          map.addSource(id, { type: "geojson", data });
          if (id === citiesSourceId) {
            map.addLayer({
              id: "city-glow",
              type: "circle",
              source: id,
              paint: {
                "circle-color": "#f59e0b",
                "circle-radius": ["interpolate", ["linear"], ["get", "visit_count"], 1, 14, 40, 34],
                "circle-opacity": 0.85,
                "circle-stroke-color": "#ffffff",
                "circle-stroke-width": 2,
              },
            });
          } else {
            map.addLayer({
              id: "place-dot",
              type: "circle",
              source: id,
              paint: {
                "circle-color": [
                  "match",
                  ["get", "kind"],
                  "shop",
                  "#c2410c",
                  "landmark",
                  "#6d28d9",
                  "#0f766e",
                ],
                "circle-radius": 8,
                "circle-stroke-color": "#ffffff",
                "circle-stroke-width": 1.5,
              },
            });
          }
        }
      };
      setSource(citiesSourceId, { type: "FeatureCollection", features: cityFeatures });
      setSource(placesSourceId, { type: "FeatureCollection", features: placeFeatures });

      const pts = [...cityFeatures, ...placeFeatures];
      if (pts.length) {
        const bounds = new maplibregl.LngLatBounds();
        for (const f of pts) bounds.extend(f.geometry.coordinates);
        map.fitBounds(bounds, { padding: 60, maxZoom: 10 });
      }
    }

    function selectCityById(id) {
      selectedCityId.value = id;
      selectedPlaceId.value = null;
      loadPlaces();
    }

    function selectCity(city) {
      selectCityById(city.id);
    }

    function selectPlaceById(id) {
      selectedPlaceId.value = id;
      tab.value = "timeline";
    }

    function selectPlace(place) {
      selectPlaceById(place.id);
    }

    async function addCity() {
      if (!addCityName.value.trim()) return;
      try {
        const city = await (await api("/cities", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ name: addCityName.value.trim() }),
        })).json();
        addCityName.value = "";
        cities.value = await (await api("/cities")).json();
        selectedCityId.value = city.id;
        await loadPlaces();
        toast("已添加城市");
      } catch (e) {
        toast(String(e.message || e));
      }
    }

    async function addPlace() {
      if (!addPlaceName.value.trim() || selectedCityId.value == null) return;
      try {
        const place = await (await api("/places", {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            name: addPlaceName.value.trim(),
            kind: addPlaceKind.value,
            city_id: selectedCityId.value,
          }),
        })).json();
        addPlaceName.value = "";
        await loadPlaces();
        selectPlaceById(place.id);
        toast("已添加地点");
      } catch (e) {
        toast(String(e.message || e));
      }
    }

    function onPickFiles(e) {
      pickedFiles.value = Array.from(e.target.files || []);
    }

    async function addVisit() {
      if (!selectedPlace.value) return;
      busy.value = true;
      try {
        const visit = await (await api(`/places/${selectedPlace.value.id}/visits`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({
            at_local: visitForm.date || null,
            rating: Number(visitForm.rating) || null,
            review: visitForm.review,
          }),
        })).json();
        for (const file of pickedFiles.value) {
          await uploadSingle(file, visit.id);
        }
        pickedFiles.value = [];
        visitForm.review = "";
        await loadAll();
        toast("已记录到访");
      } catch (e) {
        toast(String(e.message || e));
      } finally {
        busy.value = false;
      }
    }

    async function uploadSingle(file, visitId) {
      const form = new FormData();
      form.append("file", file);
      if (visitId != null) form.append("visit_id", String(visitId));
      await api("/media", { method: "POST", body: form });
    }

    async function removePlace(place) {
      if (!window.confirm(`删除地点「${place.name}」及其到访记录？`)) return;
      await api(`/places/${place.id}`, { method: "DELETE" });
      if (selectedPlaceId.value === place.id) selectedPlaceId.value = null;
      await loadAll();
    }

    async function removeVisit(visit) {
      if (!window.confirm("删除这条到访记录？")) return;
      await api(`/visits/${visit.id}`, { method: "DELETE" });
      await loadAll();
    }

    async function removeMedia(item) {
      if (!window.confirm("删除这条媒体？")) return;
      await api(`/media/${item.id}`, { method: "DELETE" });
      await loadAll();
    }

    async function exportBackup() {
      const res = await api("/backup");
      const blob = await res.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = res.headers.get("content-disposition")
        ? "travel-footprints-backup.zip"
        : "travel-footprints-backup.zip";
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
      toast("已导出备份");
    }

    async function doRestore(e) {
      const file = e.target.files && e.target.files[0];
      if (!file) return;
      if (!window.confirm("整体恢复会覆盖当前全部数据，确认继续？")) return;
      const form = new FormData();
      form.append("file", file);
      try {
        await api("/restore", { method: "POST", body: form });
        await loadAll();
        toast("恢复完成");
      } catch (err) {
        toast(String(err.message || err));
      } finally {
        e.target.value = "";
      }
    }

    const fmtDate = tfFmtDate;
    const stars = tfStars;

    // ---------- M4 路书（ADR-0008） ----------
    const rbView = ref("list");
    const rbList = ref([]);
    const rbNewMode = ref("driving"); // 新建路书时的模式（一次性；进编辑器后可再改）
    const rbFilter = ref("");
    const rbBusy = ref(false);
    const rbEditor = ref(emptyEditorState());
    // 列表内展开预览（手风琴，一次一本）：展开的 id + 该本详情。点行时先用列表行自带的数据
    // （header 本身带几何/里程/环线）立即出图，再并发拉详情 /routebooks/{id}（补 points/stops）、
    const rbExpandedId = ref(null);
    const rbExpandedBook = ref(null);
    const rbExpandedProfile = ref(null); // /routebooks/{id}/elevation-profile
    const rbExpandedThumbGeom = ref(false); // 展开的书有没有已存几何（有才出小地图/SVG 缩略图）
    const rbExpandedThumb = ref("");       // 小地图建不出来时的 SVG 折线兜底（空串 = 走小地图）
    // 骑行星标会话缓存/在途表：key=`${id}:${updated_epoch}`。首查要在内存建路网图（数秒级），
    // 故列表加载就对骑行书后台预热；拉到就回填到该行的 stats.quality → 表头星标即时出现
    // （星标只此一处展示，展开面板不再重复）。带 updated_epoch 使改书后自动失效重查。
    const rbQualityCache = new Map();      // key → 评分对象（仅成功者入库）
    const rbQualityPending = new Map();    // key → 进行中的 Promise（防重复发）
    // 距离过滤（km，空 = 该侧无界）；与模式筛选一起喂 filterRoutebooks。
    const rbFilterDistMin = ref(null);
    const rbFilterDistMax = ref(null);
    // 展开面板里的"途经点"一行（环线=除锚点外全算途经；普通=去掉首尾）。
    const rbExpandedWaypoints = computed(() => {
      const book = rbExpandedBook.value;
      if (!book) return [];
      const points = book.points || [];
      const mid = book.loop ? points.slice(1) : points.slice(1, -1);
      return mid.map((p) => p.name || "未命名");
    });
    // 展开面板里的"停靠"一行（route_stop：线上任意位置的打标）。
    const rbExpandedStops = computed(() => {
      const book = rbExpandedBook.value;
      if (!book) return [];
      return (book.stops || []).map((st) => st.name || RB_STOP_LABELS[st.stop_type] || "停靠");
    });
    // 展开面板：路线小地图容器就绪与否（几何 ≥2 点才有得画）。
    const rbThumbGeomReady = computed(() => {
      const book = rbExpandedBook.value;
      const geo = book && book.geometry && book.geometry.geojson;
      return !!(geo && geo.coordinates && geo.coordinates.length >= 2);
    });
    // 展开面板：沿途关键点列表（保存时随 stats 快照落库；缩略图与信息行共用）。
    // 快照里街道在前、景点在后（按权重/距离排），此处按沿路线累计里程重排 = 起点→终点顺序。
    const rbExpandedLandmarks = computed(() => {
      const book = rbExpandedBook.value;
      const st = (book && book.stats) || {};
      const kps = Array.isArray(st.landmarks) ? st.landmarks : [];
      const named = orderLandmarksAlongRoute(
        ((book && book.geometry && book.geometry.geojson) || {}).coordinates,
        kps.filter((kp) => kp && kp.name)
      );
      return named.slice(0, 5);
    });
    // 展开面板：海拔剖面渲染（同编辑器画法；无剖面 → null → 模板隐藏）。
    const rbExpandedElev = computed(() =>
      renderElevSvg(rbExpandedProfile.value, { highlightIdx: null })
    );
    // 环绕中心"露出"会话 latch：查看已保存书时默认隐藏；一旦新建草稿/有改动就置 true，
    // 并保持到离开编辑器（避免"刚保存完自己的环线，面板立刻消失"）。
    const rbCenterRevealed = ref(false);
    watch(
      () => loopCenterBaseVisible(rbEditor.value),
      (v) => { if (v) rbCenterRevealed.value = true; }
    );
    // 面板/橙点可见性：会话 latch 已露出，或当前是新建草稿/已改动（兜住 latch 的一个 tick 延迟）。
    const rbShowLoopCenter = computed(() => {
      const s = rbEditor.value;
      return !!(s && s.loopMode && (rbCenterRevealed.value || s.id == null || s.dirty));
    });
    // 标点经纬度文本（调试开关开时，逐点显示在各自「地名」输入框正下方）。
    function fmtCoord(lat, lng) {
      if (lat == null || lng == null) return "";
      return `${Number(lat).toFixed(5)}, ${Number(lng).toFixed(5)}`;
    }
    // 切城市取数状态（PBF 优先/Overpass 降级）：显示"区域数据准备中/就绪（来源）"
    const rbRegionStatus = ref("");
    // 地图内嵌图例：默认隐藏，点"图例"按钮开关
    const rbShowLegend = ref(false);
    // 在线底图开关（**仅编辑器 rbMap**，默认关、持久化）：true=在线 OSM 栅格、false=本地矢量。
    // 首页看板固定用在线栅格，**不受本开关影响**（见 ensureMap）。
    const onlineBase = ref(window.localStorage.getItem("tf-online-base") === "1");
    watch(onlineBase, (v) => window.localStorage.setItem("tf-online-base", v ? "1" : "0"));
    function toggleOnlineBase() {
      onlineBase.value = !onlineBase.value;
      if (rbMap) setLocalBase(rbMap, !onlineBase.value);
    }
    // 调试开关（**仅路书编辑器**，默认开、持久化）：在各「地名」输入框正下方显示该点
    // 经纬度，用于定位"标点落错位置/规划异常"类问题。默认开 → 仅显式关过（"0"）才关。
    const debugMarkerCoords = ref(window.localStorage.getItem("tf-debug-marker-coords") !== "0");
    watch(debugMarkerCoords, (v) => window.localStorage.setItem("tf-debug-marker-coords", v ? "1" : "0"));
    // 地图记忆（**仅编辑器**）：记住上次选中的城市（名 + 中心坐标），重进编辑器即居中该城市；
    // 不恢复上次平移/缩放后的镜头（简化实现）。首次=首都北京。
    const lastCity = ref(parseLastCity(window.localStorage.getItem("tf-last-city")) || defaultLastCity());
    watch(lastCity, (v) => window.localStorage.setItem("tf-last-city", JSON.stringify(v || defaultLastCity())));
    // PBF 管理（设置页）：本地清单 + 手动下载（唯一下载入口）+ 进度。
    const pbfItems = ref([]);
    const pbfQuery = ref("");
    const pbfBusy = ref(false);
    const pbfJob = reactive({ running: false, progress: 0, message: "" });
    let rbMap = null;
    let rbMarkers = [];

    const filteredRbList = computed(() =>
      filterRoutebooks(rbList.value, {
        mode: rbFilter.value,
        distMin: rbFilterDistMin.value,
        distMax: rbFilterDistMax.value,
      })
    );

    function rbSet(action) {
      rbEditor.value = editorReducer(rbEditor.value, action);
    }

    // 海拔剖面 + 爬坡单元：POST /planner/profile（本地 DEM 优先）后绘图。
    const rbElevProfile = ref(null);
    // 沿途关键点（主要街道段 + 地标景点），随 /planner/profile 一起回来；地图上画成常驻
    // 胶囊卡片。后端已把条数限死在 ≤5，这里再兜一次——宁可少标，不铺满。
    const rbLandmarks = ref([]);
    // 海拔剖面：平滑曲线 + 爬坡淡色带 + 峰顶序号圆点。渲染本体已抽到 logic_routebook.renderElevSvg
    // （列表预览共用同一段画法）；这里只是把编辑器全局态（剖面 + 高亮下标）喂进去。
    const elevSvgHtml = computed(() =>
      renderElevSvg(rbElevProfile.value, { highlightIdx: rbClimbHlIdx.value })
    );
    // 骑行质量评分。两个来源、按到达先后覆盖：
//   1) 规划响应里每条候选自带的 quality（不带海拔，切换备选零请求秒换）
//   2) /planner/profile 返回的 quality（带海拔，更准）——后到者优先
    const rbQuality = ref(null);
    const rbStarsHtml = computed(() => {
      const q = rbQuality.value;
      if (!q || q.stars == null) return "";
      return `<span class="rb-stars" title="综合 ${q.overall} / 5">${starsToHtml(q.stars)}</span>`;
    });
    // 分项小分芯片（维度名 + 分数），供面板渲染。
    const rbQualityChips = computed(() => {
      const q = rbQuality.value;
      if (!q || !q.dimensions) return [];
      return Object.keys(q.dimensions)
        .filter((k) => q.dimensions[k].available)
        .map((k) => ({ key: k, label: (q.labels && q.labels[k]) || k, score: q.dimensions[k].score }));
    });
    // 爬坡单元列表（连续上升段）：点一行 → 地图高亮对应段。
    const rbClimbs = computed(() => (rbElevProfile.value && rbElevProfile.value.climbs) || []);
    const rbClimbHlIdx = ref(null); // 当前高亮的爬坡单元下标（null=无）
    let rbClimbHlWaiting = false; // style 未就绪时挂一次 style.load 重画，避免重复注册
    function focusRbClimb(i) {
      rbClimbHlIdx.value = rbClimbHlIdx.value === i ? null : i;
      drawRbClimbHighlight(true);
    }
    // 重画高亮段（fit=true 时顺带把视角框到该段；路线变化时传 false 只更新几何不抢视角）。
    function drawRbClimbHighlight(fit) {
      if (!rbMap) return;
      const idx = rbClimbHlIdx.value;
      const cl = idx == null ? null : rbClimbs.value[idx];
      let features = [];
      let bbox = null;
      if (cl) {
        const line = rbRouteLineString();
        const seg = line ? sliceLineByKm(line.coordinates, cl.d0_km, cl.d1_km) : [];
        if (seg.length >= 2) {
          features = [{ type: "Feature", geometry: { type: "LineString", coordinates: seg }, properties: {} }];
          const lngs = seg.map((c) => c[0]);
          const lats = seg.map((c) => c[1]);
          bbox = [[Math.min(...lngs), Math.min(...lats)], [Math.max(...lngs), Math.max(...lats)]];
        }
      }
      const fc = { type: "FeatureCollection", features };
      // style 未 load 时 addSource 会抛 "Style is not done loading"：挂 once('style.load') 待就绪重画。
      try {
        if (rbMap.getSource("rb-climb-hl")) rbMap.getSource("rb-climb-hl").setData(fc);
        else {
          rbMap.addSource("rb-climb-hl", { type: "geojson", data: fc });
          rbMap.addLayer({
            id: "rb-climb-hl-layer",
            type: "line",
            source: "rb-climb-hl",
            layout: { "line-cap": "round", "line-join": "round" },
            paint: { "line-color": "#e11d48", "line-width": 6, "line-opacity": 0.85 },
          });
        }
      } catch (_e) {
        if (!rbClimbHlWaiting) {
          rbClimbHlWaiting = true;
          rbMap.once("style.load", () => { rbClimbHlWaiting = false; drawRbClimbHighlight(false); });
        }
        return;
      }
      if (fit && bbox) {
        try { rbMap.fitBounds(bbox, { padding: 60, maxZoom: 15, duration: 400 }); } catch (_e) { /* 视角自适应失败忽略 */ }
      }
    }
    // 异步预热后端路网图：把本次规划的点交给后端在后台建图（不落盘）。
// 已就绪 → 立即返回；否则轮询到建好（期间状态行提示）。返回是否就绪。
    async function warmRbRoute() {
      const s = rbEditor.value;
      const pts = (s.points || [])
        .filter((p) => p.lat != null && p.lng != null)
        .map((p) => ({ name: p.name || "", lat: p.lat, lng: p.lng, pos_kind: p.pos_kind || "exact" }));
      if (!pts.length) return true;
      const body = { mode: s.mode || "cycling", points: pts };
      if (s.loopMode) { body.anchor = pts[0]; body.waypoints = pts.slice(1); }
      let r;
      try {
        r = await (await api("/planner/warm", {
          method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body),
        })).json();
      } catch (_e) {
        return true; // 预热端点不可用 → 让正常规划自行建图
      }
      if (r.ready) return true;
      rbRegionStatus.value = "路网准备中…";
      for (let i = 0; i < 180; i++) {
        await new Promise((res) => setTimeout(res, 1000));
        let st;
        try { st = await (await api(`/planner/warm/${r.job_id}`)).json(); } catch (_e) { continue; }
        if (st.state === "done") { rbRegionStatus.value = ""; return true; }
        if (st.state === "failed") { rbRegionStatus.value = `路网预热失败：${st.message || ""}`; return false; }
        rbRegionStatus.value = st.message || "路网准备中…";
      }
      return false;
    }

    async function loadRbElevProfile(opts = {}) {
      // 草稿→提交：海拔基于**本地当前线**走无状态端点（草稿/已存在一致，不落库）。
      //
      // 标签归属（沿途关键点）：
      //   opts.keepLandmarks=true  → 这条线的标签**已经**就位（规划响应自带 / 库内快照）。
      //     全程不碰 rbLandmarks，也不让服务端白算一份（带 ?landmarks=0）。
      //   opts.keepLandmarks=false → 没有别处的标签可用（手绘覆盖线、旧数据），
      //     由本端点兜底算一份：先清后填。
      // 序号令牌：本函数要先 await warmRbRoute（可能几十秒），期间用户完全可能切到别的
// 候选/改点。没有这个守卫时，**旧线的剖面与星级会盖到新线上**——比"慢"更糟。
      const seq = ++rbProfileSeq;
      const s = rbEditor.value;
      const line = s.source === "override" ? s.overrideGeo : s.line;
      rbClimbHlIdx.value = null;
      if (!opts.keepLandmarks) {
        rbLandmarks.value = [];         // 先清：换线/清线时旧标注不能滞留在图上
        rbQuality.value = null;
        syncRbLandmarks();
      }
      if (!line || !line.coordinates || line.coordinates.length < 2) {
        rbElevProfile.value = null;
        rbQuality.value = null;
        if (!opts.keepLandmarks) { rbLandmarks.value = []; syncRbLandmarks(); }
        return;
      }
      await warmRbRoute(); // 异步建图（未就绪则等后台建好），避免规划请求内同步阻塞
      try {
        const resp = await (await api(
          `/planner/profile${opts.keepLandmarks ? "?landmarks=0" : ""}`, {
          method: "POST",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ line }),
        })).json();
        if (seq !== rbProfileSeq) return; // 期间换了线 → 这份结果已经过期，整体丢弃
        rbElevProfile.value = resp;
        // 星级：剖面端点的更准（带海拔），覆盖候选自带的那份估算值。
        rbQuality.value = (resp && resp.quality) || rbQuality.value || null;
        // 只在"本端点负责标签"时才写：否则会拿服务端此刻的（可能为空/不同）结果，
        // 覆盖掉候选自带的那份 —— 又变回"标签闪一下没了"。
        if (!opts.keepLandmarks) {
          rbLandmarks.value = Array.isArray(resp && resp.landmarks) ? resp.landmarks : [];
        }
      } catch (_e) {
        if (seq !== rbProfileSeq) return;
        rbElevProfile.value = null;
        if (!opts.keepLandmarks) { rbLandmarks.value = []; rbQuality.value = null; }
      }
      if (seq !== rbProfileSeq) return;
      syncRbLandmarks();
      drawRbClimbHighlight(false); // 剖面/线变更后清掉旧高亮（rbClimbHlIdx 已置 null）
    }
    // 当前选中的路径段 key（点击引擎线上某段 → 高亮并可微调；null=未选）。
    const rbSelSegKey = ref(null);
    // 当前段级微调草稿：{key, coords[]}（地图画折线替代该段；null=不在微调）。
    const rbSegDraft = ref(null);
    // 当前"选中输入框"对应点 id：仅该点地图标点可拖（防误触）。
    const rbActivePointId = ref(null);
    // 当前选中输入框角色：{kind:'start'|'end'|'point', pointId?}；null=未选中。
    const rbActiveEndpoint = ref(null);
    // 地图 mousedown 时快照的端点/pending 态：mousedown 先于 input blur 触发，避免
    // "聚焦起终点输入框后点地图"时 blur 先把 rbActiveEndpoint 清空、导致加点失效。</think>// 地图 mousedown 时快照的端点/pending 态：mousedown 先于 input blur 触发，避免
    // "聚焦起终点输入框后点地图"时 blur 先把 rbActiveEndpoint 清空、导致加点失效。
    const rbClickCapture = ref(null);
    function focusRbPoint(kind, pointId) {
      rbActiveEndpoint.value = kind ? { kind, pointId } : null;
      // pointId 优先来自选中行；start/end 用端点当下 id（无则 null）。
      rbActivePointId.value =
        kind === "point"
          ? (pointId ?? null)
          : kind === "start"
          ? (rbEditor.value.points[0]?.id ?? null)
          : kind === "end"
          ? (rbEditor.value.points[rbEditor.value.points.length - 1]?.id ?? null)
          : null;
    }
    // 聚焦输入框 → 对应标点临时可拖；失焦 → 全部不可拖。
    watch(rbActivePointId, (val) => {
      if (!rbMap) return;
      for (const { id, m } of rbMarkers) {
        try { m.setDraggable(id === val); } catch (_e) {}
      }
    });

    async function loadRbList() {
      rbList.value = await (await api("/routebooks")).json();
      // 后台预热骑行书星标（不阻塞列表）：已落库快照的（stats.quality）不用再热，
      // 只补老书/保存时没算出星级的；拉到即回填表头。
      for (const b of rbList.value) {
        if (b.mode === "cycling" && !(b.stats && b.stats.quality)) fetchRbQuality(b);
      }
    }

    // 无状态规划/备选的公共请求体（草稿与已存在统一走 stateless 端点，不落库）。
    function rbPlanBody() {
      const s = rbEditor.value;
      return {
        mode: s.mode,
        points: pointsToPayload(s.points),
        stops: s.stops.map((st) => ({
          name: st.name || "",
          lat: st.lat ?? null,
          lng: st.lng ?? null,
          pos_kind: st.posKind || "none",
          stop_type: st.stop_type || "scene",
          stop_note: st.stop_note || "",
        })),
        manual_segments: JSON.stringify(s.manualSegments || {}),
      };
    }

    async function createRb() {
      // 草稿 → 提交：新建 = 本地草稿（不进库），编辑完点"保存"才 POST。
      // 名字固定从空开始：nameManual=false → 随点选起终点自动命名（suggestRoutebookName）。
      rbSet({ type: "draftNew", name: "", mode: rbNewMode.value });
      rbAutoFitted = false; // 新书首次自动出候选时框一次视角
      rbView.value = "editor";
      await nextTick();
      ensureRbMap();
      syncRbMap({ fitViewport: true });
      loadRbElevProfile(); // 空线 → 置 null，不请求
    }

    const _demPrefetched = new Set(); // 会话内去重：同一路线 bbox 只预取一次
    function prefetchDem(bbox) {
      if (!bbox) return;
      const key = bbox.map((v) => Math.round(v * 1000) / 1000).join(",");
      if (_demPrefetched.has(key)) return;
      _demPrefetched.add(key);
      // 后台预热 3D 地形（共用后端 LRU 缓存）；离线/失败静默——视口惰性仍会兜底。
      fetch("/api/dem/prefetch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ bbox, minzoom: 8, maxzoom: 11 }),
      }).catch(() => {});
    }

    async function openRb(id) {
      rbBusy.value = true;
      try {
        const book = await (await api(`/routebooks/${id}`)).json();
        rbSet({ type: "load", book });
        prefetchDem(bboxOfLine(book?.geometry?.geojson?.coordinates));
        rbAutoFitted = false; // 打开另一本书：允许自动出候选时重新框视角
        rbCenterRevealed.value = false; // 重新打开 → 环绕中心回到"查看态"隐藏（改过才再露出）
        rbView.value = "editor";
        await nextTick();
        ensureRbMap();
        // 初次打开 → 等 style 就绪后适配路径全景（需求 5/6）
        syncRbMap({ fitViewport: true });
        if (rbMap && rbMap.isStyleLoaded()) fitRbAll();
        else rbMap && rbMap.once("style.load", () => fitRbAll());
        // 未选城市时拉全量地点池作默认跨城匹配（需求 3 不选城市也能命中本地地名）
        if (rbEditor.value.cityId == null) {
          rbSelectCity(null, { auto: true }); // auto：注入默认城市池不算用户改动（不置 dirty）
        }
        // 库内沿途关键点快照优先上屏（保存时随 stats 落库）；剖面端点回来再覆盖权威版
        const snapKps = (book.stats && book.stats.landmarks) || [];
        if (snapKps.length) applyCandidateStats({ landmarks: snapKps });
        loadRbElevProfile({ keepLandmarks: snapKps.length > 0 });
      } catch (e) {
        toast(String(e.message || e));
      } finally {
        rbBusy.value = false;
      }
    }

    // 离开编辑器前：本地有未保存修改 → 确认；确认才丢弃本地态。
    function rbLeaveGuard() {
      const s = rbEditor.value;
      if (s.dirty && !window.confirm("有未保存的修改，离开将丢失，继续吗？")) return false;
      return true;
    }

    // 真正离开编辑器回列表（不含确认）；backToRbList 与 goView 共用。
    function _leaveEditorToList() {
      rbView.value = "list";
      rbPendingAdd.value = false;
      rbCenterRevealed.value = false; // 离开编辑器 → 会话 latch 复位
      rbSet({ type: "clearOverride" }); // 本地草稿/覆盖线随离开丢弃
      removeRbMap();
      // 释放后端进程内路网图（不落盘，离开即回收内存）
      api("/planner/release", { method: "POST", keepalive: true }).catch(() => {});
      loadRbList();
    }

    function backToRbList() {
      if (!rbLeaveGuard()) return;
      _leaveEditorToList();
    }

    // 顶栏切换（看板/路书/设置）：处在编辑器时，任何切换都视为"离开编辑器"——
    // 有未保存修改先确认，然后回列表（含再次点「路书」：原来只改 view，view 本就是
    // routebooks → 没反应，旧草稿还留着）。
    function goView(v) {
      if (view.value === "routebooks" && rbView.value === "editor") {
        if (!rbLeaveGuard()) return;
        _leaveEditorToList();
      }
      if (v !== "routebooks") destroyRbThumbMap(); // 离开路书页即拆小地图（WebGL 上下文不滞留）
      view.value = v;
      if (v === "settings") loadPbfs(); // 进设置页拉本地 PBF 清单
    }

    // 统一提交（草稿=POST 建书 + 几何；已存在=单次 PATCH 全字段）。之后清 dirty。
    async function saveRb() {
      const s = rbEditor.value;
      rbBusy.value = true;
      try {
        const base = {
          // 兜底名：本体名 > 自动命名 > "未命名路书"（防止空名落库成列表空白行）
          name: s.name.trim() || suggestRoutebookName(s) || "未命名路书",
          mode: s.mode,
          points: pointsToPayload(s.points),
          stops: s.stops.map((st) => ({
            name: st.name || "",
            lat: st.lat ?? null,
            lng: st.lng ?? null,
            pos_kind: st.posKind || "none",
            stop_type: st.stop_type || "scene",
            stop_note: st.stop_note || "",
          })),
          manual_segments: JSON.stringify(s.manualSegments || {}),
          loop: !!s.loopMode,
          // 空串 "" = 清除（PATCH 过滤 null，无法送 null）；仅环线且有坐标时写真实中心。
          loop_center: s.loopMode && s.loopCenter && s.loopCenter.hasCoords
            ? JSON.stringify({ name: s.loopCenter.name || "", lat: s.loopCenter.lat, lng: s.loopCenter.lng })
            : "",
        };
        // 本地几何（engine line 或 override 线）；里程有就带上（防误判手输）
        const geoLine = s.source === "override" ? s.overrideGeo : s.line;
        const geoFields = {};
        if (geoLine && geoLine.coordinates && geoLine.coordinates.length >= 2) {
          geoFields.geometry_source = s.source;
          geoFields.geometry_json = JSON.stringify(geoLine);
          geoFields.mileage_km = s.mileageKm;
          geoFields.mileage_manual = !!s.mileageManual;
          geoFields.duration_min = s.durationMin;
        } else if (s.mileageKm != null) {
          geoFields.mileage_km = s.mileageKm;
          geoFields.mileage_manual = !!s.mileageManual;
        }
        let book;
        if (!s.id) {
          // 草稿 → POST 建书（骨架+点）；有几何再补一次 PATCH
          book = await (await api("/routebooks", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              name: base.name, mode: s.mode,
              points: base.points, stops: base.stops,
              loop: base.loop, loop_center: base.loop_center,
            }),
          })).json();
          if (geoFields.geometry_json || geoFields.mileage_km !== undefined) {
            book = await (await api(`/routebooks/${book.id}`, {
              method: "PATCH",
              headers: { "content-type": "application/json" },
              body: JSON.stringify(geoFields),
            })).json();
          }
        } else {
          // 已存在 → 单次 PATCH
          book = await (await api(`/routebooks/${s.id}`, {
            method: "PATCH",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ ...base, ...geoFields }),
          })).json();
        }
        rbSet({ type: "load", book });
        rbSet({ type: "saved" }); // 清 dirty
        await loadRbList();
        syncRbMap({ fitViewport: true });
        // 保存后库内 stats 快照已含沿途关键点；标签保持在线不闪断，剖面后台刷新
        const freshKps = (book.stats && book.stats.landmarks) || [];
        if (freshKps.length) applyCandidateStats({ landmarks: freshKps });
        loadRbElevProfile({ keepLandmarks: freshKps.length > 0 });
        toast("已保存");
      } catch (e) {
        rbSet({ type: "setError", error: String(e.message || e) });
        toast(String(e.message || e));
      } finally {
        rbBusy.value = false;
      }
    }

    // 草稿 → 提交：编辑只改本地（reducer 置 dirty），保存时统一写库。以下函数不再触网。
    function patchRbPoints() {
      // 点/停靠的一切增删改已由 reducer 更新本地 + dirty，随"保存"统一落库。
    }

    // 自动生成备选：起终点齐备即出多条；之后任何路径输入变化防抖重算（不再需要手动按钮）。
    // 序号令牌：只有最新一次请求的结果落地，避免拖点连发时旧响应覆盖新结果。
    let rbAutoTimer = null;
    let rbAutoSeq = 0;
    let rbAutoFitted = false; // 每本书首次出候选时框一次视角，之后不抢视角
    // 剖面/星级请求的序号令牌：丢弃"已经换了线才回来"的旧响应（见 loadRbElevProfile）。
    let rbProfileSeq = 0;
    // 在途规划计数：rbBusy 由"还有几个规划在跑"决定，而不是"我的 seq 是否仍是最新"。
    // 后者有个漏洞——请求 A 被 B 顶掉时 A 不清（对，交给 B），但要是 B 自己也没跑到
    // finally（早退/异常路径），就再没人清了，界面卡在"规划中"且保存按钮一直置灰。
    // 计数只认"谁真的在跑、谁真的跑完了"，最后一个退出的一定会清。
    let rbPlanInflight = 0;

    function scheduleAutoPlan() {
      if (rbAutoTimer) clearTimeout(rbAutoTimer);
      rbAutoTimer = setTimeout(autoPlanRb, 400);
    }

    // 规划输入指纹：当前候选集合是"哪一份输入"算出来的（失败重试时判据——同输入的失败
    // 不该把还能用的候选清掉：400/超时多发生在建图慢/网络抖动，旧候选对同一输入仍然有效）。
    let rbCandPlanKey = "";
    const rbPlanKeyOf = (s) => JSON.stringify({
      pts: (s.points || []).filter((p) => p.lat != null && p.lng != null).map((p) => [p.lat, p.lng]),
      mode: s.mode,
      ms: s.manualSegments || {},
      loop: !!s.loopMode,
      center: s.loopCenter ? [s.loopCenter.lat, s.loopCenter.lng] : null,
      src: s.source,
    });

    // 候选自带「沿途关键点 + 骑行星级」→ 切换/重算选中即零请求换标注与星级
    // （不必等剖面端点转一圈：那一圈还要先建图、算海拔、算评分）。
    function applyCandidateStats(cand) {
      rbLandmarks.value = Array.isArray(cand && cand.landmarks) ? cand.landmarks : [];
      // 候选的星级不带海拔，是即时估算；剖面端点回来会用带海拔的精确值覆盖（后到者优先）。
      rbQuality.value = (cand && cand.quality) || null;
      syncRbLandmarks();
    }

    // 生成/刷新备选（无状态端点，不落库）。loop 模式走 /planner/loop，其余走 /planner/alternatives。
    async function autoPlanRb() {
      const s = rbEditor.value;
      if (!s) return;
      const clearCands = () => {
        if ((rbEditor.value.routeCandidates || []).length) rbSet({ type: "clearRouteCandidates" });
      };
      // 早退也要重画地图：否则"设了环绕中心但还没设锚点 / 规划返回空"时，
      // 中心标记（及新增点）不会立刻出现在图上（只清候选不 sync）。
      const clearAndSync = () => { clearCands(); syncRbMap({ fitViewport: false }); };
      if (s.source === "override") return clearAndSync(); // 手绘覆盖线：不规划
      const located = (s.points || []).filter((p) => p.lat != null && p.lng != null);
      // 环线模式：起终点合并为单锚点，另有触发门槛（见 loopPlanGate）——无途经点时
      // 必须设「环绕中心」才规划，否则后端按"过锚点现成环"自动生成，多半不符预期、白耗算力。
      if (s.loopMode) {
        const gate = loopPlanGate(s);
        if (!gate.ok) {
          const hasCenter = s.loopCenter && s.loopCenter.hasCoords;
          const msg = gate.reason === "no-anchor"
            ? (hasCenter
              ? "已设「环绕中心」，但还没设「环形起点」：环线需要起点（锚点）。请点地图或输入地名设环形起点。"
              : "环线需要先设「环形起点」：请点地图或输入地名设起点。")
            : "环线未设「环绕中心」：自动生成的环线多半不符合预期。请先设「环绕中心」（湖心/景区中心，绕其成环），或加途经点手动勾勒闭合链。";
          rbSet({ type: "setError", error: msg });
          return clearAndSync();
        }
      } else if (located.length < 2) {
        // 输入不足以规划：给可操作提示（此前静默 → 像是"没生成"）。
        rbSet({ type: "setError", error: located.length === 1 ? "还缺终点：请再点一次地图（或填地名）设终点。" : "" });
        return clearAndSync();
      }

      const seq = ++rbAutoSeq;
      const tryKey = rbPlanKeyOf(s); // 本次规划输入的指纹（失败时判"旧候选是否仍有效"）
      rbPlanInflight += 1;
      rbBusy.value = true;
      try {
        let data;
        if (s.loopMode) {
          // 环线：锚点 + 途经点 → /planner/loop（无途经=现成环多候选；有途经=闭合链）
          const pts = pointsToPayload(s.points);
          const lc = s.loopCenter;
          data = await (await api("/planner/loop", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({
              mode: s.mode,
              anchor: pts[0],
              waypoints: pts.slice(1),
              // 环绕中心：设了就绕该点出环（后端忽略途经点）；未设=过锚点。
              center: lc && lc.hasCoords
                ? { name: lc.name || "", lat: lc.lat, lng: lc.lng, pos_kind: lc.posKind || "exact" }
                : null,
              stops: s.stops.map((st) => ({
                name: st.name || "", lat: st.lat ?? null, lng: st.lng ?? null,
                pos_kind: st.posKind || "none", stop_type: st.stop_type || "scene", stop_note: st.stop_note || "",
              })),
              manual_segments: JSON.stringify(s.manualSegments || {}),
            }),
          })).json();
        } else {
          data = await (await api("/planner/alternatives", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify(rbPlanBody()),
          })).json();
        }
        if (seq !== rbAutoSeq) return; // 过期响应丢弃
        const cands = (data.candidates || []).map((cand) => ({
          line: cand.line,
          distanceKm: cand.distance_km,
          timeMin: cand.time_min,
          landmarks: cand.landmarks, // 沿途关键点随候选返回：切换零请求秒换标注
          quality: cand.quality,     // 骑行星级也随候选返回（不带海拔的估算，剖面回来再校准）
        }));
        if (!cands.length) {
          clearCands();
          // 空结果给出可操作提示（此前静默 → 看着像"没生成"）。
          rbSet({
            type: "setError",
            error: s.loopMode
              ? (s.loopCenter && s.loopCenter.hasCoords
                ? "未找到环绕该中心的环线：该点附近路网不成环（如湖心/景区中心周边为树状路网或环湖路有缺口）。可改设「环形起点」到环湖路上、或加途经点手动勾勒。"
                : "未找到经过该锚点的现成环（≥10km）：请把环线起点放在环路上，或加途经点勾勒。")
              : "未找到可行路线：起终点可能不在同一路网、被水域/禁行隔开或距离过远。请调整点位或改名重试。",
          });
          syncRbMap({ fitViewport: false }); // 空结果也重画：保证中心/点标记照常显示
          return;
        }
        rbSet({ type: "setError", error: "" });
        // 用户在**这次请求在途期间**手选过候选吗？冷启动建图动辄十几到几十秒，这段
        // "规划中"里用户完全可能去点别的备选；结果一落地就把他顶回 #0，看起来就是
        // "切换没成功"（且和缩放相关——缩放正是等待期里最自然的操作）。
        // 先记下此刻的选择，setRouteCandidates 会把它清成 null。
        const keepSel = rbEditor.value.selectedCandidateIdx;
        rbSet({ type: "setRouteCandidates", candidates: cands });
        rbCandPlanKey = tryKey; // 候选的"出生输入"——此后同输入的失败不再清它们
        // 手选过且索引仍有效 → 沿用；否则（首次规划/候选变少）才回默认首条。
        const pickIdx = keepCandidateIdx(keepSel, cands.length);
        rbSet({ type: "selectRouteCandidate", idx: pickIdx, auto: true }); // 不置 dirty
        applyCandidateStats(cands[pickIdx]); // 标签随规划结果即时上屏（不等剖面端点）
        syncRbMap({ fitViewport: !rbAutoFitted });
        rbAutoFitted = true;
        loadRbElevProfile({ keepLandmarks: true }); // 剖面/评分后台补；标签已就位不清
      } catch (e) {
        if (seq === rbAutoSeq) {
          rbSet({ type: "setError", error: String(e.message || e) });
          // 只有"输入变了"才清旧候选；同输入的失败（建图慢/网络抖动）保留，
          // 否则会出现"缩放/点击等操作碰上慢请求 → 绿线突然没了"的观感。
          if (tryKey !== rbCandPlanKey) clearCands();
        }
      } finally {
        rbPlanInflight -= 1;
        if (rbPlanInflight <= 0) { rbPlanInflight = 0; rbBusy.value = false; }
      }
    }

    // 点地图备选线 / 面板行 → 切换当前选择（候选保留，可反复切；同步海拔剖面）。
    function fmtDuration(min) {
      if (min == null || Number.isNaN(Number(min))) return "—";
      const m = Math.round(Number(min));
      return m >= 60 ? `${Math.floor(m / 60)}小时${m % 60}分` : `${m}分`;
    }
    function selectRbCandidate(idx) {
      const s = rbEditor.value;
      if (!s.routeCandidates || !s.routeCandidates[idx]) return;
      rbSet({ type: "selectRouteCandidate", idx });
      applyCandidateStats(s.routeCandidates[idx]); // 切换即换标签（零请求）
      rbSelSegKey.value = null;
      syncRbMap({ fitViewport: false });
      loadRbElevProfile({ keepLandmarks: true });
    }

    // 最近一次地图加点 id（浮动撤销条用）。撤掉该点。
    const rbLastAddedId = ref(null);
    let rbUndoTimer = null;

    function showRbUndo() {
      if (rbUndoTimer) clearTimeout(rbUndoTimer);
      rbUndoTimer = setTimeout(() => (rbLastAddedId.value = null), 5000);
    }

    function undoRbLastAdd() {
      const s = rbEditor.value;
      if (rbLastAddedId.value == null) return; // 草稿也可撤销（无 id 本地编辑）
      rbSet({ type: "undoLastPoint" });
      rbLastAddedId.value = null;
      if (rbUndoTimer) {
        clearTimeout(rbUndoTimer);
        rbUndoTimer = null;
      }
      patchRbPoints();
    }

    // 添加途经点交互：点"添加途经点"→ 立即建一个可编辑途经行（输入框可填地名）
    // + 进入 pending 地图选点态（点地图填充该行）。再点按钮取消 pending（行保留可删）。
    const rbPendingAdd = ref(false);

    function addRbWaypoint() {
      const s = rbEditor.value;
      if (!s) return; // 草稿也可加途经点（无 id 本地编辑，随保存落库）
      if (rbPendingAdd.value) {
        rbPendingAdd.value = false; // 再点取消选点态
        return;
      }
      rbSet({ type: "addPoint", id: Date.now(), role: "waypoint", lat: null, lng: null });
      rbPendingAdd.value = true;
    }

    // 起点/终点/途经点：输入名失焦/Enter 时匹配当前城市地点池。
    // idx = 路径点序（含端点）：0=起点，末=终点，中间=途经。
    // isEndpoint='start'|'end' 时若点不足自动补占位行（让起点/终点框始终可输入）。
    function ensureRbEndpoint(role) {
      // role='start' 至少要 1 点（index 0）；'end' 至少 2 点（末位）。
      const s = rbEditor.value;
      if (role === "start" && s.points.length === 0) {
        rbSet({ type: "addPoint", id: Date.now(), role: "start", lat: null, lng: null });
      } else if (role === "end" && s.points.length < 2) {
        // 0 点时先起占位起点，再起占位终点；1 点时只补占位终点。
        if (s.points.length === 0) rbSet({ type: "addPoint", id: Date.now(), role: "start", lat: null, lng: null });
        rbSet({ type: "addPoint", id: Date.now() + 1, role: "end", lat: null, lng: null });
      }
    }

    async function setRbPointName(idx, e, role) {
      const s = rbEditor.value;
      const name = (e.target.value || "").trim();
      if (!name) return;
      ensureRbEndpoint(role); // 输入框为空书首次输入时自动补起点/终点占位行
      let targetIdx;
      if (role === "start") targetIdx = 0;
      else if (role === "end") targetIdx = rbEditor.value.points.length - 1;
      else targetIdx = idx;
      // 先解析跨城前缀：支持"成都 广都"带空格 与 "都江堰南桥"无空格连写两种写法。
      // 拆出城市前缀后，若跨城则先切城拉好地点池再用剩余地名匹配。
      let head = null, tail = name;
      const sp = name.indexOf(" ");
      if (sp > 0) {
        const h = name.slice(0, sp);
        if ((cities.value || []).some((c) => c.name === h && c.lat != null)) {
          head = h;
          tail = name.slice(sp + 1).trim();
        }
      }
      if (!head) {
        // 无空格连写：取最长城市名前缀
        let best = null;
        for (const c of cities.value || []) {
          if (c.name && c.lat != null && name.startsWith(c.name) && name.length > c.name.length) {
            if (!best || c.name.length > best.name.length) best = c;
          }
        }
        if (best) {
          head = best.name;
          tail = name.slice(best.name.length).trim();
        }
      }
      if (head && tail) {
        const cHit = (cities.value || []).find((c) => c.name === head && c.lat != null);
        if (cHit && cHit.id !== s.cityId) {
          if (rbCityFlyControl && rbCityFlyControl._sel) rbCityFlyControl._sel.value = String(cHit.id);
          await rbSelectCity(cHit.id); // 等地点池就绪
          rbSet({ type: "setPointName", idx: targetIdx, name: tail });
          const cur = rbEditor.value.points[targetIdx];
          if (cur && !cur.candidates.length) patchRbPoints();
          return;
        }
      }
      rbSet({ type: "setPointName", idx: targetIdx, name });
      // 多匹配时等用户从候选点选，不立即发后端 PATCH（load 会清 candidates）。
      const after = rbEditor.value;
      const p = after.points[targetIdx];
      if (p && p.candidates && p.candidates.length) {
        return;
      }
      // 本地零匹配 → 在线地理编码（Nominatim+Photon 并行，DESIGN §9 边界内匿名外发）。
      // 本地零匹配时 reducer 已挂 searching=true，UI 显示"在线搜索中..."避免误显未匹配。
      if (p && !p.hasCoords && !p.candidates.length && p.searching) {
        const q = head && tail ? tail : name;
        // 城市提示：城市前缀 head 优先（无论是否本地城市）；否则用地图当前城市。
        // 避免无城市限定时把独特/同名地名错匹配到全国别处（如"南桥"被搜到外地）。
        let cityHint = null;
        if (head && tail) cityHint = head;
        else if (s.cityId != null) {
          const cc = (cities.value || []).find((c) => c.id === s.cityId);
          if (cc) cityHint = cc.name;
        }
        const hintParam = cityHint ? `&city_hint=${encodeURIComponent(cityHint)}` : "";
        try {
          const res = await (await api(`/geocode?q=${encodeURIComponent(q)}${hintParam}`)).json();
          if (res && res.length) {
            const onlineCands = res
              .filter((r, i, arr) => {
                // 去重：同名同点只留第一个（Nominatim+Photon 并行结果常重复）
                const k = `${r.name}|${Math.round((r.lat ?? 0) * 1e5)}|${Math.round((r.lng ?? 0) * 1e5)}`;
                return arr.findIndex((x) => `${x.name}|${Math.round((x.lat ?? 0) * 1e5)}|${Math.round((x.lng ?? 0) * 1e5)}` === k) === i;
              })
              .map((r, i) => ({
                id: `online-${i}`,
                name: r.name,
                lat: r.lat,
                lng: r.lng,
                kind: null,
                source: "online",
                display: r.display,
              }));
            // 单匹配直接填坐标并飞过去 + 保存；多匹配挂候选等用户点选（**不 patch**，
            // 否则 PATCH→load 会 normalizePoints 清掉 candidates，候选顿时消失）。
            if (onlineCands.length === 1) {
              rbSet({ type: "pickCandidate", idx: targetIdx, candidate: onlineCands[0] });
              flyRbTo(onlineCands[0].lat, onlineCands[0].lng);
              patchRbPoints();
            } else {
              rbSet({ type: "setCandidates", idx: targetIdx, candidates: onlineCands });
            }
            return;
          }
        } catch (err) {
          // 在线失败/超时 → 静默降级到"未匹配用地图选点"
          console.warn("geocode failed:", err);
        }
        // 在线空结果/失败 → 清 searching 标志，UI 才显示"未匹配用地图选点"
        rbSet({ type: "clearSearching", idx: targetIdx });
      }
      // 需求 3：本地单匹配或输入名匹配到坐标后，地图放大到该点。
      const settled = rbEditor.value.points[targetIdx];
      if (settled && settled.hasCoords) {
        flyRbTo(settled.lat, settled.lng);
      }
      patchRbPoints();
    }

    // 选地名后地图同步放大（需求 3）：单匹配/点选候选后 flyTo 该点 zoom 13。
    function flyRbTo(lat, lng, zoom = 13) {
      if (rbMap && lat != null && lng != null) {
        rbMap.flyTo({ center: [lng, lat], zoom, duration: 600 });
      }
    }

    function pickRbCandidate(idx, candidate) {
      const s = rbEditor.value;
      // 草稿（新建、无 id）也允许点选候选：只更新本地编辑器；有 id 才回写后端。
      rbSet({ type: "pickCandidate", idx, candidate });
      flyRbTo(candidate.lat, candidate.lng);
      if (s.id) patchRbPoints();
    }

    // 途经点拖拽换序（HTML5 drag）：手柄 dragstart 存来源 index，行 drop 落目标。
    let rbDragFrom = null;
    function onWpDragStart(idx, e) {
      rbDragFrom = idx;
      if (e.dataTransfer) e.dataTransfer.effectAllowed = "move";
    }
    function onWpDrop(idx, e) {
      const from = rbDragFrom;
      rbDragFrom = null;
      if (from == null || from === idx) return;
      const s = rbEditor.value;
      const moved = s.points[from];
      if (!moved) return;
      rbSet({ type: "reorderWaypoint", id: moved.id, toIndex: idx });
      patchRbPoints();
    }

    // 起点/终点手动改坐标（输入框 @change）。草稿也可用。
    function setRbEndpointCoord(which, e) {
      const s = rbEditor.value;
      const patch = {};
      if (e.target.dataset.field === "lat") patch.lat = e.target.value;
      else patch.lng = e.target.value;
      rbSet({ type: "setEndpointCoord", which, ...patch });
      patchRbPoints();
    }

    // 途经点手动改坐标（输入框 @change）。草稿也可用。
    function setRbWaypointCoord(p, e) {
      const s = rbEditor.value;
      const patch = {};
      if (e.target.dataset.field === "lat") patch.lat = e.target.value;
      else patch.lng = e.target.value;
      rbSet({ type: "setWaypointCoord", id: p.id, ...patch });
      patchRbPoints();
    }

    function onRbMapClick(e) {
      const s = rbEditor.value;
      // 草稿也可用（无 id 本地编辑，随保存落库）
      const { lng, lat } = e.lngLat;
      if (s.drawMode) {
        rbSet({ type: "drawVertex", lng, lat });
        return;
      }
      // 段级微调中：点地图 = 选中该位置最近的道路（后端查这条路的路网点），不画虚线。
      if (rbSegDraft.value) {
        scheduleRbPickRoad(lng, lat, s.mode);
        return;
      }
      // 点击备选线 → 立即切换当前选择（同步海拔/里程；候选保留可反复切）。
      // 候选层只画"未选中"的线路，选中线由 rb-route 叠加，故此处不会误触当前线。
      const canHit = rbMap.queryRenderedFeatures(e.point, { layers: ["rb-candidates-layer"] });
      const candFeat = canHit.find((f) => f.properties && f.properties.candIdx != null);
      if (candFeat) {
        selectRbCandidate(candFeat.properties.candIdx);
        return;
      }
      // 点击路径线 → 选段（查命中 feature 的 segKey；命中才选，否则忽略不误触）
      const hit = rbMap.queryRenderedFeatures(e.point, { layers: ["rb-route"] });
      const segFeat = hit.find((f) => f.properties && f.properties.segKey != null);
      if (segFeat) {
        rbSelSegKey.value = segFeat.properties.segKey;
        syncRbMap({ fitViewport: false });
        return;
      }
      rbSelSegKey.value = null;
      // 需求：地图选点只有在"选中了对输入框"（或 pending 添加态）后才生效，防误触。
      // 用 mousedown 快照而非当下值：避免"聚焦输入框后点地图"时 blur 先清掉端点。
      const cap = rbClickCapture.value;
      rbClickCapture.value = null; // 一次性消费
      const pending = cap ? cap.pending : rbPendingAdd.value;
      const ep = cap ? cap.ep : rbActiveEndpoint.value;
      if (pending) {
        // pending：优先填充最近的无坐标途经行（点"+ 添加途经点"建的那个），
        // 无则新建一个途经点。
        const empty = s.points.find((p, i) => i >= 1 && i < s.points.length - 1 && !p.hasCoords);
        const id = empty ? empty.id : Date.now();
        if (empty) {
          rbSet({ type: "movePoint", id, lat, lng });
        } else {
          rbSet({ type: "addPoint", id, lat, lng, role: "waypoint" });
        }
        rbPendingAdd.value = false; // 消费掉待选点态
        rbLastAddedId.value = id;
        showRbUndo();
        patchRbPoints();
        reverseRbPointName(id, lat, lng);
        return;
      }
      // 未选中输入框 → 地图点击不响应（不误加点）。
      if (!ep) return;
      if (ep.kind === "center") {
        // 环绕中心：点地图设中心点（湖心/景区中心，可无路网），反查地名回填。
        rbSet({ type: "setLoopCenter", lat, lng });
        syncRbMap({ fitViewport: false }); // 立即出标记（不等 400ms 防抖的自动规划）
        patchRbPoints();
        reverseRbCenterName(lat, lng);
        return;
      }
      if (ep.kind === "start") {
        if (s.points.length === 0) {
          const id = Date.now();
          rbSet({ type: "addPoint", id, lat, lng, role: "start" });
          rbLastAddedId.value = id;
          patchRbPoints();
          reverseRbPointName(id, lat, lng);
        } else {
          relocateRbEndpoint(s.points[0].id, lat, lng);
        }
        return;
      }
      if (ep.kind === "end") {
        if (s.points.length === 1) {
          const id = Date.now();
          rbSet({ type: "addPoint", id, lat, lng, role: "end" });
          rbLastAddedId.value = id;
          patchRbPoints();
          reverseRbPointName(id, lat, lng);
        } else if (s.points.length >= 2) {
          const last = s.points[s.points.length - 1];
          relocateRbEndpoint(last.id, lat, lng);
        }
        return;
      }
      // kind === "point"：选中的是某途经/已有坐标点 → 填充（若空）或移动（若已有坐标）。
      const pt = ep.pointId != null ? s.points.find((p) => p.id === ep.pointId) : null;
      if (pt) {
        rbSet({ type: "movePoint", id: pt.id, lat, lng });
        rbLastAddedId.value = pt.id;
        showRbUndo();
        patchRbPoints();
        // 原 coord == null（刚 add 的空途经行）→ 逆地理命名；已有坐标的移动则不改名
        if (!pt.hasCoords) reverseRbPointName(pt.id, lat, lng);
      }
    }

    // 段级手绘：把草稿折线存为该段 manual_segment；删除则清除该段手绘。
    function commitRbSegDraft() {
      const s = rbEditor.value;
      const d = rbSegDraft.value;
      if (!d || d.coords.length < 2) return;
      // d.key = seq pair（全点下标）；端点点即 s.points[seq]
      const aSeq = Number(d.key.split(":")[0]);
      const bSeq = Number(d.key.split(":")[1]);
      const pa = s.points[aSeq];
      const pb = s.points[bSeq];
      // 首尾补途经点坐标，保证与相邻 engine 段无缝拼接（后端拼接按首个坐标衔接）。
      const full = d.coords.slice();
      if (pa && (full[0][0] !== pa.lng || full[0][1] !== pa.lat)) full.unshift([pa.lng, pa.lat]);
      if (pb && (full[full.length - 1][0] !== pb.lng || full[full.length - 1][1] !== pb.lat)) full.push([pb.lng, pb.lat]);
      const manual = { ...(s.manualSegments || {}) };
      manual[d.key] = { a: aSeq, b: bSeq, line: { type: "LineString", coordinates: full } };
      rbSet({ type: "setManualSegments", segments: manual });
      rbSegDraft.value = null;
      // 固化控制点并触发无状态引擎重算（草稿/已存在通用，不落库）：段沿这些控制点走路网真实路。
      (async () => await patchRbManualSegmentsAndRecalc())();
      syncRbMap({ fitViewport: false });
    }
    let rbPickTimer = null;
    function scheduleRbPickRoad(lng, lat, mode) {
      if (rbPickTimer) clearTimeout(rbPickTimer);
      rbPickTimer = setTimeout(() => { pickRbRoad(lng, lat, mode); }, 300);
    }
    // 点击坐标 → 后端查最近道路；把该道路两端路网节点纳入控制点（去重同段）。
    async function pickRbRoad(lng, lat, mode) {
      const s = rbEditor.value;
      const d = rbSegDraft.value;
      if (!d) return; // 草稿也可用（/nearest-road 无状态）
      let hit = null;
      try {
        hit = await (await api(`/nearest-road?lat=${lat}&lng=${lng}&mode=${encodeURIComponent(mode)}`)).json();
      } catch (_e) {
        toast("该位置无可走道路（可能路网未覆盖或断网）");
        return;
      }
      const pts = [hit.u, hit.v].filter(Boolean).map((c) => [Math.round(c[0] * 1e6) / 1e6, Math.round(c[1] * 1e6) / 1e6]);
      const cur = d.coords;
      let coords = cur.slice();
      for (const c of pts) {
        const last = coords[coords.length - 1];
        if (!last || last[0] !== c[0] || last[1] !== c[1]) coords.push(c);
      }
      if (coords.length === cur.length) return; // 同一路段重复点击，无变化
      rbSegDraft.value = { ...d, coords };
      syncRbMap({ fitViewport: false });
    }
    function removeRbSeg(key) {
      const s = rbEditor.value;
      const manual = { ...(s.manualSegments || {}) }; // 草稿也可删手绘段
      delete manual[key];
      rbSet({ type: "setManualSegments", segments: manual });
      rbSelSegKey.value = null;
      (async () => await patchRbManualSegmentsAndRecalc())();
      syncRbMap({ fitViewport: false });
    }
    function rbSegDraftToggle() {
      if (rbSegDraft.value) rbSegDraft.value = null;
      else if (rbSelSegKey.value) rbSegDraft.value = { key: rbSelSegKey.value, coords: [] };
    }
    function rbSegCancelDraft() {
      rbSegDraft.value = null;
    }
    async function patchRbManualSegmentsAndRecalc() {
      // 草稿→提交：手绘段已在本地 manualSegments（reducer setManualSegments 置 dirty）；
      // 这里只做**无状态重算**让线沿手绘控制点走真实路；保存时才把 manual_segments 写库。
      try {
        await autoPlanRb();
      } catch (err) {
        toast(String(err.message || err));
      }
    }

    // 坐标 → 附近地名/邮政地址（匿名 Nominatim reverse）。仅当点当前是自动名/空才覆盖，
    // 用户已手动输入的名称不覆盖。
    // 点地图重新定位起/终点（环线模式下起点即"环形起点"/锚点）：落点距原点明显偏离
    // （>1km）= 重新选点，旧地名已不适用 → 先清旧名，再按新坐标反查。
    // 修 bug：此前只 movePoint 不动 name，导致环线锚点换了位置却仍显示上一个地名。
    function relocateRbEndpoint(id, lat, lng) {
      const p = rbEditor.value.points.find((x) => x.id === id);
      const reselect = shouldRefreshPointName(p, lat, lng);
      rbSet({ type: "movePoint", id, lat, lng });
      if (reselect) rbSet({ type: "renamePoint", id, name: "" });
      patchRbPoints();
      if (reselect) reverseRbPointName(id, lat, lng);
    }

    async function reverseRbPointName(id, lat, lng) {
      if (lat == null || lng == null) return;
      let rev = null;
      try {
        rev = await (await api(`/reversegeocode?lat=${lat}&lng=${lng}`)).json();
      } catch (_e) {
        /* 逆地理失败 → 保留"途经点 N" */
      }
      const p = rev && rbEditor.value.points.find(
        (x) => x.hasCoords && Math.abs(x.lat - lat) < 1e-5 && Math.abs(x.lng - lng) < 1e-5
      );
      if (!p) return;
      const isAuto = !p.name || /^途经点 \d+$/.test(p.name);
      if (!isAuto) return; // 用户已手动输入/匹配地名，不动
      if (!rev.name) return;
      rbSet({ type: "renamePoint", id: p.id, name: rev.name });
      patchRbPoints();
    }

    // 环绕中心反查地名（点地图设中心后回填；坐标变了才填，防串台）。
    async function reverseRbCenterName(lat, lng) {
      let rev = null;
      try {
        rev = await (await api(`/reversegeocode?lat=${lat}&lng=${lng}`)).json();
      } catch (_e) {
        /* 逆地理失败 → 保留空名（不阻塞规划） */
      }
      const c = rbEditor.value.loopCenter;
      if (!rev || !rev.name || !c || !c.hasCoords) return;
      if (Math.abs(c.lat - lat) < 1e-5 && Math.abs(c.lng - lng) < 1e-5) {
        rbSet({ type: "renameLoopCenter", name: rev.name });
      }
    }

    // 环绕中心 UI 处理器（输入地名匹配 / 清除 / 候选点选）。
    // 都立即 syncRbMap（不等 400ms 防抖的自动规划）——保证中心标记即时增删/改位。
    function setRbLoopCenterName(e) {
      rbSet({ type: "setLoopCenterName", name: e.target.value });
      syncRbMap({ fitViewport: false });
      patchRbPoints();
    }
    function clearRbLoopCenter() {
      rbSet({ type: "clearLoopCenter" });
      syncRbMap({ fitViewport: false });
      patchRbPoints();
    }
    function pickRbLoopCenterCandidate(c) {
      rbSet({ type: "pickLoopCenterCandidate", candidate: c });
      syncRbMap({ fitViewport: false });
      patchRbPoints();
    }

    // ---- 底图覆盖感知：拉并集覆盖 + 出框静默补切（本地 PBF）/ 提示下载（无 PBF）----
    // 原则：本地 PBF 覆盖 → 静默补切（无提示、不联网）；落到所有本地 PBF 之外 → 留白 + 提示下载。
    let rbCoverage = null; // /api/tiles/coverage 缓存
    let rbTileEnsureBusy = false; // 同一时刻只跑一个补切任务
    let rbTileVersion = 0; // 覆盖更新后 bump，给瓦片 URL 加版本参数强刷已缓存的 204
    let rbTilePromptKey = ""; // 已提示下载的视口键（避免平移时反复弹确认）
    // 矢量底图源最大 zoom（与 mapstyle region source / 后端 HIGH_MAXZOOM 对齐）；更高 zoom
    // 由 MapLibre overzoom，故覆盖判定把 zoom 夹到该值，避免 z17+ 永远"未覆盖"而空转补切。
    const TILE_SRC_MAXZOOM = 16;

    async function loadCoverage() {
      try {
        rbCoverage = await (await api("/tiles/coverage")).json();
      } catch (_e) {
        /* 拉取失败 → 保留旧值 */
      }
      return rbCoverage;
    }

    // 覆盖更新后让可见瓦片重新取：给 region 源 tiles 模板附版本参数（破坏 MapLibre 的 204 缓存）。
    function refreshRbTiles() {
      if (!rbMap) return;
      rbTileVersion += 1;
      try {
        const src = rbMap.getSource("region");
        if (src && typeof src.setTiles === "function") {
          src.setTiles([`/api/tiles/{z}/{x}/{y}?v=${rbTileVersion}`]);
        }
      } catch (_e) {
        /* 源未就绪 → 忽略 */
      }
    }

    async function pollTilesJob(jobId, tries = 300) {
      for (let i = 0; i < tries; i++) {
        await new Promise((r) => setTimeout(r, 500));
        let st;
        try {
          st = await (await api(`/tiles/ensure/${jobId}`)).json();
        } catch (_e) {
          continue;
        }
        if (st.state !== "running") return st;
      }
      return { state: "timeout" };
    }

    function rbViewportBounds() {
      const bb = rbMap.getBounds();
      return { south: bb.getSouth(), west: bb.getWest(), north: bb.getNorth(), east: bb.getEast() };
    }

    // ---- PBF 管理（设置页）：本地清单 + 手动下载（唯一下载入口）+ 进度 ----
    async function loadPbfs() {
      try {
        const r = await (await api("/pbf")).json();
        pbfItems.value = r.items || [];
      } catch (_e) {
        pbfItems.value = [];
      }
    }

    function fmtBytes(n) {
      if (!n && n !== 0) return "—";
      if (n >= 1048576) return `${(n / 1048576).toFixed(0)} MB`;
      if (n >= 1024) return `${(n / 1024).toFixed(0)} KB`;
      return `${n} B`;
    }

    async function pollPbfJob(jobId, tries = 3600) {
      for (let i = 0; i < tries; i++) {
        await new Promise((r) => setTimeout(r, 500));
        let st;
        try {
          st = await (await api(`/pbf/job/${jobId}`)).json();
        } catch (_e) {
          continue;
        }
        pbfJob.progress = st.progress || 0;
        pbfJob.message = st.message || "";
        if (st.state !== "running") return st;
      }
      return { state: "timeout" };
    }

    // 输入地名（如"成都"）→ resolve（取省份/大小/是否已有）→ 用户确认 → 下载 → 轮询进度 → 补切。
    async function downloadPbfByPlace() {
      const q = (pbfQuery.value || "").trim();
      if (!q) return;
      pbfBusy.value = true;
      pbfJob.running = true;
      pbfJob.progress = 0;
      pbfJob.message = "解析区域…";
      try {
        let info;
        try {
          info = await (
            await api("/pbf/resolve", {
              method: "POST",
              headers: { "content-type": "application/json" },
              body: JSON.stringify({ query: q }),
            })
          ).json();
        } catch (e) {
          toast(`无法解析「${q}」：${String(e.message || e)}`);
          return;
        }
        const region = (info.region && (info.region.name || info.region.id)) || q;
        const mb = info.size_bytes ? `${(info.size_bytes / 1048576).toFixed(0)}MB` : "大小未知";
        if (info.local_present) {
          // 已下载过 → 不重复下载；更新走列表里对应的「更新」按钮
          toast(`本地已有「${region}」PBF，请在下方列表点「更新」`);
          return;
        }
        if (!window.confirm(`下载「${region}」PBF（约 ${mb}）并切底图？\n（需联网，仅此一次）`)) return;
        const resp = await (
          await api("/pbf/download", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ query: q, slice: true }),
          })
        ).json();
        const st = await pollPbfJob(resp.job_id);
        if (st.state === "done") {
          toast(`「${region}」PBF 就绪`);
          await loadPbfs();
          await loadCoverage();
          refreshRbTiles();
        } else {
          toast(st.message || "下载失败");
        }
      } catch (e) {
        toast(String(e.message || e));
      } finally {
        pbfBusy.value = false;
        pbfJob.running = false;
        pbfJob.progress = 0;
        pbfJob.message = "";
      }
    }

    // 更新：针对**已下载**的某个 PBF（覆盖重下）；与"下载新区域"分开（不同按钮）。
    async function updatePbf(item) {
      if (!item) return;
      if (!window.confirm(`重新下载「${item.name}」并覆盖原文件？\n（需联网）`)) return;
      pbfBusy.value = true;
      pbfJob.running = true;
      pbfJob.progress = 0;
      pbfJob.message = "解析来源…";
      try {
        const resp = await (
          await api("/pbf/update", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ rel_path: item.rel_path }),
          })
        ).json();
        const st = await pollPbfJob(resp.job_id);
        if (st.state === "done") {
          toast(`「${item.name}」已更新`);
          await loadPbfs();
        } else {
          toast(st.message || "更新失败");
        }
      } catch (e) {
        toast(String(e.message || e));
      } finally {
        pbfBusy.value = false;
        pbfJob.running = false;
        pbfJob.progress = 0;
        pbfJob.message = "";
      }
    }

    async function deletePbf(item) {
      if (!item) return;
      if (!window.confirm(`删除本地 PBF「${item.name}」？（已切的瓦片不受影响）`)) return;
      try {
        await api("/pbf", {
          method: "DELETE",
          headers: { "content-type": "application/json" },
          body: JSON.stringify({ rel_path: item.rel_path }),
        });
        toast("已删除");
        await loadPbfs();
      } catch (e) {
        toast(String(e.message || e));
      }
    }

    async function ensureRbTilesForViewport() {
      if (!rbMap) return;
      const bounds = rbViewportBounds();
      const zoom = Math.min(rbMap.getZoom(), TILE_SRC_MAXZOOM);
      if (!rbCoverage) await loadCoverage();
      // 覆盖判定含 zoom：并集内但 zoom 超过已切档（如框内 z15 而只切到 z14）仍需补切。
      if (tilesCovered(bounds, zoom, rbCoverage)) return;
      if (rbTileEnsureBusy) return;
      const bbox = [bounds.south, bounds.west, bounds.north, bounds.east];
      let plan;
      try {
        plan = await (
          await api("/tiles/plan", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ bbox }),
          })
        ).json();
      } catch (_e) {
        return;
      }
      if (!plan.pbf_present) {
        // 无本地 PBF → 只提示去设置手动下载（**绝不自动联网下载**）
        const key = gridCellsOf(bounds).join("|");
        if (key === rbTilePromptKey) return;
        rbTilePromptKey = key;
        toast("本地无该区域底图数据，请到「设置 → 离线地图数据」下载对应省份 PBF");
        return;
      }
      // 有本地 PBF → 静默补切（无提示、不联网）
      rbTileEnsureBusy = true;
      try {
        const resp = await (
          await api("/tiles/ensure", {
            method: "POST",
            headers: { "content-type": "application/json" },
            body: JSON.stringify({ bbox, allow_download: false }),
          })
        ).json();
        if (resp.state === "no_pbf") {
          rbTilePromptKey = gridCellsOf(bounds).join("|");
          toast("本地无该区域底图数据，请到「设置 → 离线地图数据」下载对应省份 PBF");
          return;
        }
        const st = resp.job_id ? await pollTilesJob(resp.job_id) : resp;
        if (st.state === "done") {
          await loadCoverage();
          refreshRbTiles();
        }
      } catch (_e) {
        /* 静默：失败留白可重试，不影响路网包与规划 */
      } finally {
        rbTileEnsureBusy = false;
      }
      // 补切期间视口可能已移到新区域 → 收尾再检一次（已覆盖则直接返回）。
      const zNow = rbMap ? Math.min(rbMap.getZoom(), TILE_SRC_MAXZOOM) : 0;
      if (rbMap && !tilesCovered(rbViewportBounds(), zNow, rbCoverage)) {
        setTimeout(() => ensureRbTilesForViewport(), 120);
      }
    }

    function ensureRbMap() {
      if (rbMap) return;
      // 容器可能尚未挂载：openRb 设 rbView='editor' 后 await nextTick() 调本函数，
      // 但 <div id="rb-map"> 在 v-else(rbView!=='list') 的 rb-editor 块里，一次
      // nextTick 不一定让嵌套 v-else 的 DOM 就绪（Vue 3 已知时序）。缺席时报
      // "Container not found" 且后续 setData 全静默失效——路径线/底图不画。
      // 此处等一帧重试，仍不在则放弃（下次 sync 会再触发本函数）。
      const el = document.getElementById("rb-map");
      if (!el) {
        if (ensureRbMap._pending) return;
        ensureRbMap._pending = true;
        requestAnimationFrame(() => {
          ensureRbMap._pending = false;
          ensureRbMap();
        });
        return;
      }
      // 恢复上次选中城市（localStorage，仅城市中心；不恢复镜头）；首次无记录 → 首都北京。看板不参与。
      const storedCity = window.localStorage.getItem("tf-last-city");
      const lc = parseLastCity(storedCity) || defaultLastCity();
      rbMap = new maplibregl.Map({
        container: "rb-map",
        center: [lc.lng, lc.lat],
        zoom: storedCity ? 9 : 5,
        maxPitch: 85,
        style: makeBaseStyle("rb-bg"),
      });
      // 底图：本地矢量（默认）或在线 OSM 栅格（onlineBase 开）——仅编辑器受此开关管。
      rbMap.on("load", () => setLocalBase(rbMap, !onlineBase.value));
      if (typeof window !== "undefined") window.__rbMap = rbMap;
      rbMap.addControl(new maplibregl.NavigationControl({ showCompass: true, visualizePitch: true }), "top-left");
      rbMap.addControl(new Terrain3DToggle(rbMap), "top-left");
      rbMap.addControl(new SlopeToggle(rbMap, rbRouteLineString), "top-left");
      rbCityFlyControl = new CityFlyControl({
        getMap: () => rbMap,
        defaultCity: lc.name,
        onAll: () => {
          // 清空输入 → 回默认中心（首都北京），并更新记忆城市。
          rbSelectCity(null);
          lastCity.value = defaultLastCity();
          const d = defaultLastCity();
          if (rbMap) rbMap.flyTo({ center: [d.lng, d.lat], zoom: 5, duration: 600 });
        },
        onPick: async (q, m) => {
          // 输入城市名 → 在线 geocode 坐标 flyTo；若该城市刚好是本地已有城市，
          // 顺带联动地址匹配作用域（回 rbSelectCity）。
          const hit = await cityFlySearch(q, m);
          if (hit) {
            lastCity.value = { name: hit.name || q, lng: hit.lng, lat: hit.lat };
            const localCity = (cities.value || []).find((c) => c.name === hit.name);
            if (localCity) rbSelectCity(localCity.id);
            return hit;
          }
          return null;
        },
      });
      rbMap.addControl(rbCityFlyControl, "top-right");
      rbMap.on("click", onRbMapClick);
      // mousedown 快照端点/pending（先于 blur）：修复"聚焦输入框→点地图"加点失效。
      rbMap.on("mousedown", () => {
        rbClickCapture.value = { ep: rbActiveEndpoint.value, pending: rbPendingAdd.value };
      });
      rbMap.on("mousemove", (e) => {
        const f = rbMap.queryRenderedFeatures(e.point, { layers: ["rb-route", "rb-candidates-layer"] });
        rbMap.getCanvas().style.cursor = f.length ? "pointer" : "";
      });
      // 出框补切：平移/缩放停下后（去抖）检查视口是否出并集/超档，出则静默补切或提示下载。
      let rbMoveTimer = null;
      rbMap.on("moveend", () => {
        if (rbMoveTimer) clearTimeout(rbMoveTimer);
        rbMoveTimer = setTimeout(() => { ensureRbTilesForViewport(); }, 450);
      });
      // 自愈重画：style 重建 / WebGL 上下文恢复会把运行时加的 rb-* 层整套丢掉
      // （现象就是"缩放/操作后路线/备选线凭空消失"，而编辑器状态其实完好）。
      // styledata 上便宜探一下：要画的线在状态里、源却不在图上 → 整套补画（幂等）。
      rbMap.on("styledata", () => {
        const st = rbEditor.value;
        if (!st) return;
        const wantLine = !!(st.source === "override" ? st.overrideGeo : st.line);
        const wantCands = (st.routeCandidates || []).length > 0 && st.source !== "override";
        const lost = (wantLine && !rbMap.getSource("rb-line")) ||
          (wantCands && !rbMap.getSource("rb-candidates"));
        if (lost) doSyncRbMapPayload({ fitViewport: false });
      });
      loadCoverage().then(() => ensureRbTilesForViewport()); // 进编辑器先拉覆盖 + 检一次当前视口
      // 建图成功后立即同步一次路径线/标记——若本次调用源自 rAF 延迟路径，
      // syncRbMap 之前因 rbMap=null 提前返回了，这里补上，确保线不丢。
      syncRbMap({ fitViewport: true });
    }

    function removeRbMap() {
      if (!rbMap) return;
      rbMap.remove();
      rbMap = null;
      rbMarkers = [];
    }

    // ---- 段级路径渲染（引擎基线 + 手绘段叠加）----
    // 相邻途经点对的稳定 key（与后端 _seg_key 一致）：用**全点数组下标**（seq）排序组合。
    // 后端每个点由 _norm_route_points 赋 seq=全点数组下标，草稿/已存在、保存前后都稳定。
    function segKeyOf(a, b) { const lo = Math.min(a, b), hi = Math.max(a, b); return `${lo}:${hi}`; }
    // 有坐标途经点在全点数组里的下标（= 后端 seq），供段 key 用。
    function locatedSeqIdxs(s) {
      return s.points.map((p, i) => (p.hasCoords ? i : -1)).filter((i) => i >= 0);
    }
    // 在整条 line coords 里找最接近 (lng,lat) 的索引（平方欧氏足够）。
    function nearestCoordIdx(coords, lng, lat) {
      let best = 0, bd = Infinity;
      for (let i = 0; i < coords.length; i++) {
        const dx = coords[i][0] - lng, dy = coords[i][1] - lat;
        const d = dx * dx + dy * dy;
        if (d < bd) { bd = d; best = i; }
      }
      return best;
    }
    // 把整条 line（重算后已含网化手绘段）按相邻途经点切成段；
    // 该 key 有手绘段 → 橙色（手绘微调过的真实路），否则引擎段蓝。
    // 注意：渲染取整条线切割，手绘控制折线不直接当最终线（需重算网化）。
    function rbSegmentsOf(s) {
      const pts = s.points.filter((p) => p.hasCoords);
      const line = s.overrideGeo || s.line;
      if (!line || !line.coordinates || pts.length < 2) {
        return line && line.coordinates?.length >= 2
          ? [{ key: null, kind: "override", coords: line.coordinates }]
          : [];
      }
      const manual = s.manualSegments || {};
      const sex = locatedSeqIdxs(s); // 有坐标点的全点下标（= 后端 seq）
      const idx = pts.map((p) => nearestCoordIdx(line.coordinates, p.lng, p.lat));
      const out = [];
      for (let i = 0; i < pts.length - 1; i++) {
        const key = segKeyOf(sex[i], sex[i + 1]); // 段 key = seq pair（与后端 _seg_key 一致）
        const a = idx[i], b = idx[i + 1];
        const seg = line.coordinates.slice(a, b + 1);
        if (seg.length < 2) continue;
        const hand = manual[key];
        const kind = hand && hand.line && (hand.line.coordinates || []).length >= 2 ? "hand" : "engine";
        out.push({ key, kind, coords: seg });
      }
      return out;
    }

    // 沿途关键点的常驻胶囊卡片（圆点 + 细引线 + 药丸），街道冷色 / 景点暖色。
    // 用手工 project + move 跟随，而不是 maplibre Marker：靠边时要把卡片**翻到点的左侧**
    // 才不出框，这个判断每帧随平移缩放重算才准。
    let rbLandmarkEls = [];

    function positionRbLandmarks() {
      if (!rbMap) return;
      const w = rbMap.getContainer().clientWidth;
      for (const { kp, el } of rbLandmarkEls) {
        // 单字母变量名避开 p/c/v/m/t/b——test_frontend_fields.py 按"前缀.字段"正则扫源码，
// 连注释里的示例都算，这里用 pt 就是为了不落进那个模式。
        const pt = rbMap.project([kp.lng, kp.lat]);
        el.style.left = `${pt.x}px`;
        el.style.top = `${pt.y}px`;
        // 右侧放不下（卡片约 140px）就翻到左边，避免卡在框外看不见
        el.classList.toggle("rb-landmark--flip", pt.x > w - 150);
      }
    }

    function syncRbLandmarks() {
      if (!rbMap) return;
      let host = rbMap.getContainer().querySelector(".rb-landmarks");
      if (!host) {
        host = document.createElement("div");
        host.className = "rb-landmarks";
        rbMap.getContainer().appendChild(host);
        rbMap.on("move", positionRbLandmarks);  // 平移/缩放只重算坐标，不重建 DOM
      }
      for (const { el } of rbLandmarkEls) el.remove();
      rbLandmarkEls = [];
      for (const kp of (rbLandmarks.value || []).slice(0, 5)) {
        if (!kp || kp.lat == null || kp.lng == null || !kp.name) continue;
        const el = document.createElement("div");
        el.className = `rb-landmark rb-landmark--${kp.kind === "spot" ? "spot" : "road"}`;
        const dot = document.createElement("span"); dot.className = "rb-landmark-dot";
        const lead = document.createElement("span"); lead.className = "rb-landmark-lead";
        const pill = document.createElement("span"); pill.className = "rb-landmark-pill";
        pill.textContent = kp.name;
        el.append(dot, lead, pill);   // 翻面时 flex-direction: row-reverse 自动镜像
        host.appendChild(el);
        rbLandmarkEls.push({ kp, el });
      }
      positionRbLandmarks();
    }

    function doSyncRbMapPayload(opts = {}) {
      // 真正往 rbMap 上画路径线/标记——必须 style 已 load（addSource 在 style
      // 未就绪时静默失败，rb-line 不进 sources，路径线不画）。由 syncRbMap 在
      // 确认 style 就绪后调（style 未 load 时挂 once('style.load') 重试）。
      // 注意：style.load 事件触发时 isStyleLoaded() 可能仍返回 false（事件先于
      // 状态机更新），故此处不靠 isStyleLoaded 守卫，直接尝试 addSource。
      // opts.fitViewport=true 时 fitBounds 路径全景；用户交互后调（拖点/加点）
      // 传 false 不抢视角。重算/初次加载默认 true。
      if (!rbMap) return false;
      const s = rbEditor.value;
      // 段级渲染：引擎各段蓝、手绘段橙；属性带 segKey 供地图点击选段。
      const segs = rbSegmentsOf(s);
      const fc = {
        type: "FeatureCollection",
        features: segs.map((seg) => ({
          type: "Feature",
          geometry: { type: "LineString", coordinates: seg.coords },
          properties: { segKey: seg.key, kind: seg.kind },
        })),
      };
      if (rbMap.getSource("rb-line")) rbMap.getSource("rb-line").setData(fc);
      else {
        rbMap.addSource("rb-line", { type: "geojson", data: fc });
        rbMap.addLayer({
          id: "rb-route",
          type: "line",
          source: "rb-line",
          paint: {
            "line-color": [
              "match", ["get", "kind"], "hand", "#f59e0b", "override", "#0d9488", "#2563eb",
            ],
            "line-width": 3,
            "line-opacity": 0.9,
          },
        });
      }
      // 坡度着色开着时，路线一变就重取（后端本地 DEM 算坡度）
      if (rbSlopeOn && rbMap.getLayer("rb-slope-layer")) {
        const line = rbRouteLineString();
        if (line) applyRouteSlope(rbMap, line);
      }
      // 有爬坡单元高亮时，路线一变重画高亮段（跟着新线走，不抢视角）
      if (rbClimbHlIdx.value != null) drawRbClimbHighlight(false);
      // 备选路线：相同路段（≥2 条候选共用）实心浅绿、差异路段半透明浅绿；当前选中线由
      // rb-route 叠加显示（故候选层不画选中线，避免叠色与点击误触）。
      const cands = (s.routeCandidates || []).filter((c) => c && c.line);
      if (cands.length >= 1 && s.source !== "override") {
        const runs = splitCandidatesByCommon(cands.map((c) => c.line));
        const selIdx = s.selectedCandidateIdx;
        const features = [];
        runs.forEach((candRuns, i) => {
          if (i === selIdx) return; // 选中线走 rb-route
          for (const run of candRuns) {
            if (run.coords.length < 2) continue;
            features.push({
              type: "Feature",
              geometry: { type: "LineString", coordinates: run.coords },
              properties: { candIdx: i, shared: run.shared },
            });
          }
        });
        const candFc = { type: "FeatureCollection", features };
        if (rbMap.getSource("rb-candidates")) rbMap.getSource("rb-candidates").setData(candFc);
        else rbMap.addSource("rb-candidates", { type: "geojson", data: candFc });
        // 白色描边（casing）垫底，让绿线从底图里"浮"出来，避免浅绿看不清
        if (!rbMap.getLayer("rb-candidates-casing")) {
          rbMap.addLayer({
            id: "rb-candidates-casing",
            type: "line",
            source: "rb-candidates",
            layout: { "line-cap": "round", "line-join": "round" },
            paint: {
              "line-color": "#ffffff",
              "line-width": ["interpolate", ["linear"], ["zoom"], 8, 5.5, 14, 9],
              "line-opacity": 0.85,
            },
          });
        }
        if (!rbMap.getLayer("rb-candidates-layer")) {
          rbMap.addLayer({
            id: "rb-candidates-layer",
            type: "line",
            source: "rb-candidates",
            layout: { "line-cap": "round", "line-join": "round" },
            paint: {
              "line-color": "#16a34a",
              "line-width": ["interpolate", ["linear"], ["zoom"], 8, 3, 14, 6],
              // 共用段：实心深绿；差异段：半透明（同色淡一档）
              "line-opacity": ["case", ["get", "shared"], 1.0, 0.55],
            },
          });
        }
        // 层级：casing < 候选绿线 < 主路线（rb-route，选中的蓝线在上且仍可点选段）
        if (rbMap.getLayer("rb-candidates-layer")) rbMap.moveLayer("rb-candidates-layer", "rb-route");
        if (rbMap.getLayer("rb-candidates-casing")) rbMap.moveLayer("rb-candidates-casing", "rb-candidates-layer");
      } else if (rbMap.getSource("rb-candidates")) {
        rbMap.getSource("rb-candidates").setData({ type: "FeatureCollection", features: [] });
      }
      // 旧的选中候选高亮层已由 rb-route（选中线本身）取代，清空避免残留
      if (rbMap.getSource("rb-cand-hl")) {
        rbMap.getSource("rb-cand-hl").setData({ type: "FeatureCollection", features: [] });
      }
      // 段级微调中的控制点预览（虚线，未固化前本地展示选择的走向）
      const draft = rbSegDraft.value;
      const draftFc = draft && draft.coords.length >= 2
        ? {
            type: "FeatureCollection",
            features: [{ type: "Feature", geometry: { type: "LineString", coordinates: draft.coords }, properties: {} }],
          }
        : { type: "FeatureCollection", features: [] };
      if (rbMap.getSource("rb-seg-preview")) rbMap.getSource("rb-seg-preview").setData(draftFc);
      else if (draftFc.features.length) {
        // 方案B：点击道路自体着色（橙色实线，不再虚线拉点）
        rbMap.addSource("rb-seg-preview", { type: "geojson", data: draftFc });
        rbMap.addLayer({
          id: "rb-seg-preview-layer", type: "line", source: "rb-seg-preview",
          paint: { "line-color": "#f59e0b", "line-width": 4, "line-opacity": 0.85 },
        });
      }
      // 方案B：被选道路端点圆点（看清首尾衔接）
      const endPts = draft && draft.coords && draft.coords.length ? [draft.coords[0], draft.coords[draft.coords.length - 1]] : [];
      const endFc = endPts.length
        ? { type: "FeatureCollection", features: endPts.map((c) => ({ type: "Feature", geometry: { type: "Point", coordinates: c }, properties: {} })) }
        : { type: "FeatureCollection", features: [] };
      if (rbMap.getSource("rb-seg-ends")) rbMap.getSource("rb-seg-ends").setData(endFc);
      else if (endFc.features.length) {
        rbMap.addSource("rb-seg-ends", { type: "geojson", data: endFc });
        rbMap.addLayer({ id: "rb-seg-ends-layer", type: "circle", source: "rb-seg-ends", paint: {
          "circle-color": "#ffffff", "circle-stroke-color": "#f59e0b", "circle-stroke-width": 2, "circle-radius": 5,
        }});
      }
      // 选中段高亮层
      if (rbSelSegKey.value && segs.some((x) => x.key === rbSelSegKey.value)) {
        const sel = segs.find((x) => x.key === rbSelSegKey.value);
        const selFc = {
          type: "FeatureCollection",
          features: [{ type: "Feature", geometry: { type: "LineString", coordinates: sel.coords }, properties: {} }],
        };
        if (rbMap.getSource("rb-seg-hl")) rbMap.getSource("rb-seg-hl").setData(selFc);
        else {
          rbMap.addSource("rb-seg-hl", { type: "geojson", data: selFc });
          rbMap.addLayer({
            id: "rb-seg-hl-layer", type: "line", source: "rb-seg-hl",
            paint: { "line-color": "#dc2626", "line-width": 6, "line-opacity": 0.45 },
          });
        }
      } else if (rbMap.getLayer("rb-seg-hl-layer")) {
        rbMap.getLayer("rb-seg-hl-layer");  // no-op；setData 空清空
        const src = rbMap.getSource("rb-seg-hl");
        if (src) src.setData({ type: "FeatureCollection", features: [] });
      }
      for (const m of rbMarkers) m.m.remove();
      rbMarkers = [];
      for (const p of s.points) {
        if (!p.hasCoords) continue;
        // 仅当对应输入框被选中（active）时该标点才可拖，防误触（需求）。
        const active = rbActivePointId.value === p.id;
        // MapLibre 默认水滴图钉（角色文案只在左侧面板，不铺到地图上）。
        const marker = new maplibregl.Marker({
          draggable: active,
          color: s.source === "override" ? "#0d9488" : "#2563eb",
        })
          .setLngLat([p.lng, p.lat])
          .addTo(rbMap);
        const mid = p.id;
        marker.on("dragend", () => {
          const ll = marker.getLngLat();
          rbSet({ type: "movePoint", id: mid, lat: ll.lat, lng: ll.lng });
          patchRbPoints();
        });
        rbMarkers.push({ id: p.id, m: marker });
      }
      // 环绕中心标记（环线模式）：橙色，与路径点区分；不可拖（点地图/输入改）。
      // 查看态隐藏：与面板同规则（会话 latch 已露出，或新建草稿/已改动）——浮标必须继承
      // 同一条件，否则查看已保存路书时会冒出一个"环绕中心"。
      const lc = s.loopCenter;
      if (s.loopMode && (rbCenterRevealed.value || s.id == null || s.dirty) && lc && lc.hasCoords) {
        const cm = new maplibregl.Marker({ color: "#f97316" })
          .setLngLat([lc.lng, lc.lat])
          .addTo(rbMap);
        rbMarkers.push({ id: "loop-center", m: cm });
      }
      // 同步当前 active 点的可拖状态（新重建后 active 不变则保持可拖）
      if (rbActivePointId.value) {
        for (const { id, m } of rbMarkers) m.setDraggable(id === rbActivePointId.value);
      }
      // 适配全景（需求 5/6）：仅在 opts.fitViewport 时抢视角（重算/初次加载），
      // 用户拖点/加点后调 fit=false 不抢。
      if (opts.fitViewport) fitRbAll();
      syncRbLandmarks();  // 本函数不重建关键点（数据来自 /planner/profile），只重新定位；
                          // 放在 fit 之后，免得用拟合前的旧视角算坐标
      return true;
    }

    // fitBounds 到路径 line bbox + markers（需求 5/6 全景）。line 有数据用 line，
    // 否则仅 markers。padding 60、maxZoom 14。
    function fitRbAll() {
      if (!rbMap) return;
      const s = rbEditor.value;
      const line = s.overrideGeo || s.line || null;
      if (line && line.coordinates && line.coordinates.length) {
        const bounds = new maplibregl.LngLatBounds();
        for (const c of line.coordinates) bounds.extend(c);
        for (const { m } of rbMarkers) {
          const ll = m.getLngLat();
          try { bounds.extend([ll.lng, ll.lat]); } catch (_e) {}
        }
        try {
          rbMap.fitBounds(bounds, { padding: 60, maxZoom: 14, duration: 600 });
        } catch (_e) {}
      } else if (rbMarkers.length) {
        const bounds = new maplibregl.LngLatBounds();
        for (const { m } of rbMarkers) {
          const ll = m.getLngLat();
          bounds.extend([ll.lng, ll.lat]);
        }
        try {
          rbMap.fitBounds(bounds, { padding: 80, maxZoom: 13, duration: 600 });
        } catch (_e) {}
      }
    }

    function syncRbMap(opts = {}) {
      ensureRbMap();
      // ensureRbMap 可能因容器未就绪而 rAF 延迟建图（见其注释），此时 rbMap 仍
      // 为 null；建图成功后 ensureRbMap 会主动调一次 syncRbMap，这里直接返回避免
      // getSource/addSource 在 null 上崩。
      if (!rbMap) return;
      const paint = () => doSyncRbMapPayload(opts);
      // addSource/addLayer 需 style 已 load（否则 maplibre 静默丢，rb-line 不画）。
      // 注意竞态：maplibre 的 style.load 事件触发时 isStyleLoaded() 可能仍返回 false
      // （事件先于状态机更新）。若此时挂 once('style.load') 但事件已 fire → 永不回调
      // → 不画线不 fit（首开/首算看不到全景）。故未就绪时挂 once('load')（maplibre
      // 初始 load 必触发一次）+ rAF 兜底重查，避免事件错过。
      if (!rbMap.isStyleLoaded()) {
        if (!syncRbMap._pending) {
          syncRbMap._pending = true;
          rbMap.once("load", () => { syncRbMap._pending = false; paint(); });
          requestAnimationFrame(() => setTimeout(() => {
            if (rbMap && rbMap.isStyleLoaded()) { syncRbMap._pending = false; paint(); }
          }, 400));
        }
        return;
      }
      paint();
    }

    async function removeRb(book) {
      if (!window.confirm(`删除路书「${book.name}」？`)) return;
      await api(`/routebooks/${book.id}`, { method: "DELETE" });
      if (rbExpandedId.value === book.id) collapseRbPreview();
      await loadRbList();
    }

    // ---- 展开行的路线小地图：真·底图背景（与编辑器同一套本地矢量样式）----
// 一次只挂一个（展开谁挂谁，切走/折叠即拆，不积攒 WebGL 上下文）；interactive=false
// 不抢滚轮/手势，纯静态示意。实例建不起来（无 WebGL 等）→ 退化 SVG 折线兜底。
let rbThumbMap = null;
function destroyRbThumbMap() {
  if (rbThumbMap) {
    try { rbThumbMap.remove(); } catch (_e) { /* 已随 DOM 拆除等 */ }
    rbThumbMap = null;
  }
}
function mountRbThumbMap(book) {
  const geo = book && book.geometry && book.geometry.geojson;
  if (!geo || !geo.coordinates || geo.coordinates.length < 2) return;
  const el = document.getElementById("rb-thumb-map");
  if (!el) return; // 已折叠/切走，容器不在了
  try {
    rbThumbMap = new maplibregl.Map({
      container: el,
      style: makeBaseStyle("rb-thumb-bg"),
      interactive: false,
      attributionControl: false,
    });
  } catch (_e) {
    rbExpandedThumb.value = thumbSvgHtml(geo.coordinates, { width: 320, height: 220, closed: !!book.loop });
    return;
  }
  const coords = geo.coordinates;
  // 初始化的 load 事件必在 style 就绪后触发 → 里面 addSource/addLayer 不会静默丢
  rbThumbMap.once("load", () => {
    if (!rbThumbMap) return; // 等待期间被拆了
    rbThumbMap.addSource("rb-thumb-line", {
      type: "geojson",
      data: { type: "Feature", geometry: { type: "LineString", coordinates: coords }, properties: {} },
    });
    rbThumbMap.addLayer({ id: "rb-thumb-line-casing", type: "line", source: "rb-thumb-line",
      paint: { "line-color": "#ffffff", "line-width": 7, "line-opacity": 0.9 } });
    rbThumbMap.addLayer({ id: "rb-thumb-line-main", type: "line", source: "rb-thumb-line",
      paint: { "line-color": "#2563eb", "line-width": 4 } });
    const first = coords[0];
    const ends = [{ type: "Feature", geometry: { type: "Point", coordinates: first }, properties: { k: "start" } }];
    if (!book.loop) {
      ends.push({ type: "Feature", geometry: { type: "Point", coordinates: coords[coords.length - 1] }, properties: { k: "end" } });
    }
    rbThumbMap.addSource("rb-thumb-ends", { type: "geojson", data: { type: "FeatureCollection", features: ends } });
    rbThumbMap.addLayer({ id: "rb-thumb-ends-layer", type: "circle", source: "rb-thumb-ends", paint: {
      "circle-color": ["match", ["get", "k"], "start", "#16a34a", "#dc2626"],
      "circle-radius": 5, "circle-stroke-color": "#ffffff", "circle-stroke-width": 1.5,
    } });
    // 沿途关键点（库内 stats 快照）：景点橙点 / 街道蓝点 + 底图同款名字标注
    const kps = (book.stats && Array.isArray(book.stats.landmarks) ? book.stats.landmarks : [])
      .filter((kp) => kp && kp.name && kp.lat != null && kp.lng != null).slice(0, 5);
    if (kps.length) {
      const kpFeatures = kps.map((kp) => ({
        type: "Feature",
        geometry: { type: "Point", coordinates: [kp.lng, kp.lat] },
        properties: { name: kp.name, hot: kp.kind === "spot" ? 1 : 0 },
      }));
      rbThumbMap.addSource("rb-thumb-kp", { type: "geojson", data: { type: "FeatureCollection", features: kpFeatures } });
      rbThumbMap.addLayer({ id: "rb-thumb-kp-dot", type: "circle", source: "rb-thumb-kp", paint: {
        "circle-color": ["match", ["get", "hot"], 1, "#f59e0b", "#2563eb"],
        "circle-radius": 3.5, "circle-stroke-color": "#ffffff", "circle-stroke-width": 1.2,
      } });
      rbThumbMap.addLayer({ id: "rb-thumb-kp-label", type: "symbol", source: "rb-thumb-kp", layout: {
        "text-field": ["get", "name"], "text-font": ["Hiragino Sans GB W3"], "text-size": 10,
        "text-offset": [0, -1.1], "text-anchor": "bottom", "text-allow-overlap": false,
      }, paint: { "text-color": "#374151", "text-halo-color": "rgba(255,255,255,.9)", "text-halo-width": 1 } });
    }
    const bounds = new maplibregl.LngLatBounds();
    for (const c of coords) { try { bounds.extend(c); } catch (_e) { /* 坏点跳过 */ } }
    try { rbThumbMap.fitBounds(bounds, { padding: 24, maxZoom: 15, duration: 0 }); } catch (_e) {}
  });
}

    function collapseRbPreview() {
      rbExpandedId.value = null;
      rbExpandedBook.value = null;
      rbExpandedProfile.value = null;
      rbExpandedThumbGeom.value = false;
      rbExpandedThumb.value = "";
      destroyRbThumbMap();
    }

    // 展开序号令牌：快速点不同行时，慢的旧响应落地即作废（同 autoPlanRb 的 rbAutoSeq 手法）。
    let rbExpandSeq = 0;
    // 骑行星标：会话缓存命中即回填；在途的不重复发。拉到（或缓存里有）就写回该列表行的
    // stats.quality → 表头星标即时出现（星标只在表头展示）。失败不入缓存 → 下次还能重试。
    function fetchRbQuality(book) {
      const key = `${book.id}:${book.updated_epoch}`;
      const apply = (q) => {
        if (!q || q.stars == null) return; // 评分不可用/错误体 → 不缓存、不回填
        rbQualityCache.set(key, q);
        book.stats = { ...(book.stats || {}), quality: q };
      };
      if (rbQualityCache.has(key)) {
        apply(rbQualityCache.get(key));
        return;
      }
      if (rbQualityPending.has(key)) return; // 进行中：等它回来自然会回填
      const p = api(`/routebooks/${book.id}/quality`)
        .then((r) => r.json())
        .then((q) => apply(q))
        .catch(() => {})
        .finally(() => rbQualityPending.delete(key));
      rbQualityPending.set(key, p);
    }
    // 列表行点击：再点同一行 → 折叠；点新书 → 立即用列表行数据出骨架（小地图/信息行），
    // 再并发拉 详情 / 海拔剖面 / (骑行)星级，各自降级不互相拖累。
    async function toggleRbPreview(book) {
      if (rbExpandedId.value === book.id) {
        collapseRbPreview();
        return;
      }
      rbExpandSeq += 1;
      const seq = rbExpandSeq;
      rbExpandedId.value = book.id;
      rbExpandedBook.value = book; // header 自带几何/里程/环线 → 小地图与基础行立即出
      rbExpandedProfile.value = null;
      rbExpandedThumb.value = "";
      rbExpandedThumbGeom.value = rbThumbGeomReady.value;
      destroyRbThumbMap(); // 上一本的小地图先拆，腾出 WebGL 上下文
      if (rbExpandedThumbGeom.value) {
        await nextTick();               // 等 v-if 把 #rb-thumb-map 挂进 DOM
        if (seq === rbExpandSeq) mountRbThumbMap(book); // 期间又切走了就不挂
      }
      const keep = (fn) => (v) => { if (seq === rbExpandSeq) fn(v); };
      const bookId = book.id;
      // 详情（补 points/stops）
      api(`/routebooks/${bookId}`)
        .then((r) => r.json()).then(keep((d) => { rbExpandedBook.value = d; }))
        .catch(keep(() => {})); // 列表行数据已在，详情失败只是少几行文字，不折叠不报错
      // 海拔剖面：优先吃库里快照（保存/重算时算过就落库了，零请求秒出）；
      // 没快照（老书、或保存时无本地 DEM）才现场拉端点重算。
      if (book.stats && book.stats.elevation) {
        rbExpandedProfile.value = book.stats.elevation;
      } else {
        api(`/routebooks/${bookId}/elevation-profile`)
          .then((r) => r.json()).then(keep((p) => { rbExpandedProfile.value = p; }))
          .catch(keep(() => { rbExpandedProfile.value = false; })); // 400/失败 → "暂无海拔数据"
      }
      // 星级：表头已展示快照里的星标；缺了（老书/保存时没算出）才后台补一次，回来后回填表头
      if (book.mode === "cycling" && !(book.stats && book.stats.quality)) {
        fetchRbQuality(book);
      }
    }

    // 基于已有路书复制一本新的（几何/里程/环线/选路微调原样带过），随后展开新书供改名。
    async function duplicateRb(book) {
      rbBusy.value = true;
      try {
        const created = await (await api(`/routebooks/${book.id}/duplicate`, { method: "POST" })).json();
        await loadRbList();
        await toggleRbPreview(created);
        toast(`已复制为「${created.name}」`);
      } catch (e) {
        toast(String(e.message || e));
      } finally {
        rbBusy.value = false;
      }
    }

    // epoch 秒 → 本地「YYYY-MM-DD HH:MM」（列表预览用）。
    function fmtEpochMin(sec) {
      if (!sec) return "—";
      const d = new Date(Number(sec) * 1000);
      const p = (n) => String(n).padStart(2, "0");
      return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
    }

    // 自动取名：force=true（编辑器「自动取名」按钮）先清空解除人工态再生成；
    // force=false 只在非人工态补名（reducer 的 autoName 分支会再挡一次）。
    function rbAutoName(force) {
      if (force) rbSet({ type: "setName", name: "" }); // 清空即 nameManual=false
      const s = rbEditor.value;
      const name = suggestRoutebookName(s);
      // ⚠ no-op 必须直接返回，不能派发：autoName 派发会换新 state 对象 → 命名种子
      // watch 重跑 → 再派发…… 名字没变也这样派发就是死循环（曾把编辑器页冻死）。
      if (!name || name === s.name) return;
      rbSet({ type: "autoName", name });
    }
    // 命名种子（模式 + 环线 + 各点名）变化 → 非人工态时重算默认名（用户输入过则不动）。
    // 源必须归约成**原始值字符串**：返回数组每次都是新引用，任何 state 替换都会当成
    // "变了"再触发一次 → 与 autoName 派发互喂成死循环。
    watch(
      () => [
        rbEditor.value.nameManual,
        rbEditor.value.mode,
        rbEditor.value.loopMode,
        (rbEditor.value.points || []).map((p) => (p && p.name || "").trim()).join("|"),
      ].join(" "),
      () => rbAutoName(false)
    );

    async function downloadRes(rel, filename) {
      const res = await api(rel);
      const blob = await res.blob();
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = filename;
      a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 4000);
    }

    // 导出 GPX（编辑器底栏与列表预览面板共用）：文件名优先用路书名，非法字符换成下划线。
    async function exportRbGpx(book) {
      if (!book || book.id == null) {
        toast("请先保存路书后再导出 GPX");
        return;
      }
      const name = (book.name || "").replace(/[\\/:*?"<>|]/g, "_").trim();
      await downloadRes(`/routebooks/${book.id}/export.gpx`, `${name || "routebook"}.gpx`);
      toast("已导出 GPX");
    }

    function rbSetStopType(p, e) {
      rbSet({ type: "setStopType", id: p.id, stopType: e.target.value || null });
      patchRbPoints();
    }

    function rbRenamePoint(p, e) {
      rbSet({ type: "renamePoint", id: p.id, name: e.target.value });
      patchRbPoints();
    }

    function removeRbPoint(p) {
      rbSet({ type: "removePoint", id: p.id });
      patchRbPoints();
    }

    function setRbManualMileage(e) {
      // 草稿→提交：里程只改本地（reducer 置 dirty），随"保存"落库。
      const v = e.target.value;
      rbSet({ type: "setManualMileage", km: v !== "" ? Number(v) : null });
    }

    function patchRbMeta() {
      // 草稿→提交：元数据已本地化，无需即时 PATCH；保存时统一写。
    }

    function applyOverrideRb() {
      // 手绘覆盖线只改本地（reducer applyOverride 置 dirty），随"保存"落库。
      rbSet({ type: "applyOverride" });
      loadRbElevProfile();
      toast("已应用覆盖线（未保存；点保存后落库）");
    }

    function clearOverrideRb() {
      rbSet({ type: "clearOverride" });
      loadRbElevProfile();
    }

    watch(
      () =>
        JSON.stringify({
          pts: rbEditor.value.points,
          line: rbEditor.value.line,
          ov: rbEditor.value.overrideGeo,
          src: rbEditor.value.source,
        }),
      () => {
        if (rbView.value === "editor") {
          syncRbMap({ fitViewport: false });
          // 海拔/坡度剖面随路径同步刷新（加点/拖点/改名/手绘段变化都会触发）。
          // keepLandmarks：本 watcher 在"选中候选换线"时也会触发，而那一刻标签**已经**由
          // 候选自带（见 autoPlanRb）。不带这个标志会立刻把刚上屏的标签清空，一直空到
          // /planner/profile（还要先等建图/评分）回来——就是"规划完标签要等一会"的元凶。
          // 真正的陈旧场景由输入 watcher 负责清（见下方 scheduleAutoPlan 那个）。
          loadRbElevProfile({ keepLandmarks: true });
        }
      }
    );

    // 自动生成备选：只跟"路径输入"变化（有坐标点/mode/手绘段/环线/来源），**不含 line**——
    // 否则"选中候选换线"会反过来触发重算，形成死循环。
    watch(
      () =>
        JSON.stringify({
          pts: (rbEditor.value.points || [])
            .filter((p) => p.lat != null && p.lng != null)
            .map((p) => [p.lat, p.lng]),
          mode: rbEditor.value.mode,
          ms: rbEditor.value.manualSegments,
          loop: rbEditor.value.loopMode,
          center: rbEditor.value.loopCenter
            ? [rbEditor.value.loopCenter.lat, rbEditor.value.loopCenter.lng]
            : null,
          src: rbEditor.value.source,
        }),
      () => {
        if (rbView.value !== "editor") return;
        // 规划输入变了 → 现有标签对应的还是上一条线的走向，先撤掉（诚实：宁可空着），
        // 紧接着的 replan 会带着**新候选自带的**标签一起回来，两者同屏出现。
        rbLandmarks.value = [];
        syncRbLandmarks();
        scheduleAutoPlan();
      }
    );

    // 进入路书视图时加载列表（loadRbList 既往只在 create/delete/save 后调，
    // 首次进路书页不加载，导致“暂无路书”与后端实际有数据不符）。
    watch(
      () => view.value,
      (v) => {
        if (v === "routebooks" && rbView.value === "list") loadRbList();
      }
    );

    onMounted(async () => {
      await loadAll();
      ensureMap();
      await nextTick();
      syncMapSources();
    });

    watch([dashboard, filteredPlaces], () => syncMapSources());

    // 草稿→提交：页面刷新/关闭且编辑器有未保存修改时提示（浏览器原生对话框）。
    window.addEventListener("beforeunload", (e) => {
      // 关页/刷新也释放后端路网图（sendBeacon 不阻塞卸载）
      try { navigator.sendBeacon("/api/planner/release"); } catch (_e) { /* 忽略 */ }
      if (rbEditor.value.dirty) {
        e.preventDefault();
        e.returnValue = "";
      }
    });

    return {
      view,
      appLoading,
      tab,
      theme,
      t,
      lang,
      onTimelineScroll,
      dashboard,
      cities,
      places: filteredPlaces,
      visits: filteredVisits,
      mediaList,
      selectedCityId,
      selectedPlace,
      selectedPlaceVisits,
      toastMsg,
      filters,
      filtersOpen,
      years,
      pendingCount,
      labelCards,
      KIND_LABEL,
      addCityName,
      addPlaceName,
      addPlaceKind,
      visitForm,
      pickedFiles,
      busy,
      ICON_TRASH,
      ICON_DOWNLOAD,
      ICON_UPLOAD,
      ICON_BOARD,
      ICON_GEAR,
      citiesFilterOptions: computed(() => cities.value),
      selectCity,
      selectPlace,
      addCity,
      addPlace,
      addVisit,
      onPickFiles,
      removePlace,
      removeVisit,
      removeMedia,
      exportBackup,
      doRestore,
      fmtDate,
      stars,
      mediaOf: (visitId) => mediaByVisit.value.get(visitId) || [],
      allPendingMedia: computed(() => pendingMedia(mediaList.value)),
      // M4 路书
      rbView,
      rbList,
      rbNewMode,
      rbFilter,
      rbBusy,
      rbEditor,
      rbExpandedId,
      rbExpandedBook,
      rbExpandedProfile,
      rbExpandedThumbGeom,
      rbExpandedThumb,
      rbExpandedElev,
      rbExpandedWaypoints,
      rbExpandedStops,
      rbExpandedLandmarks,
      rbFilterDistMin,
      rbFilterDistMax,
      rbShowLoopCenter,
      rbRegionStatus,
      rbShowLegend,
      fmtCoord,
      debugMarkerCoords,
      onlineBase,
      toggleOnlineBase,
      pbfItems,
      pbfQuery,
      pbfBusy,
      pbfJob,
      loadPbfs,
      downloadPbfByPlace,
      updatePbf,
      deletePbf,
      fmtBytes,
      filteredRbList,
      rbModeLabel,
      starsToHtml,
      createRb,
      openRb,
      backToRbList,
      goView,
      saveRb,
      autoPlanRb,
      selectRbCandidate,
      fmtDuration,
      fmtEpochMin,
      rbAutoName,
      removeRb,
      toggleRbPreview,
      duplicateRb,
      exportRbGpx,
      rbSet,
      rbSetStopType,
      rbRenamePoint,
      removeRbPoint,
      setRbManualMileage,
      applyOverrideRb,
      clearOverrideRb,
      rbLastAddedId,
      undoRbLastAdd,
      addRbWaypoint,
      rbPendingAdd,      rbActivePointId,
      focusRbPoint,
      setRbLoopCenterName,
      clearRbLoopCenter,
      pickRbLoopCenterCandidate,
      rbSelSegKey,
      rbSegDraft,
      commitRbSegDraft,
      removeRbSeg,
      rbElevProfile,
      rbLandmarks,
      loadRbElevProfile,
      elevSvgHtml,
      rbQuality,
      rbStarsHtml,
      rbQualityChips,
      rbClimbs,
      rbClimbHlIdx,
      focusRbClimb,
      setRbEndpointCoord,
      setRbWaypointCoord,
      setRbPointName,
      pickRbCandidate,
      onWpDragStart,
      onWpDrop,
      rbSegDraftToggle,
      rbSegCancelDraft,
    };
  },
  template: `
    <div class="topbar">
      <div class="brand">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 21c-4-3.5-7-6.8-7-10a7 7 0 0114 0c0 3.2-3 6.5-7 10z"/><circle cx="12" cy="10" r="2.5"/></svg>
        <span>旅行足迹</span>
      </div>
      <div class="nav-group">
        <button class="nav-btn" :class="{active: view==='board'}" @click="goView('board')">{{ t('board') }}</button>
        <button class="nav-btn" :class="{active: view==='routebooks'}" @click="goView('routebooks')">{{ t('routes') }}</button>
        <button class="nav-btn" :class="{active: view==='settings'}" @click="goView('settings')">{{ t('settings') }}</button>
      </div>
      <div class="topbar-right">
        <span v-if="pendingCount" class="badge" title="待精分的媒体">待精分 {{ pendingCount }}</span>
        <button class="nav-btn theme-toggle" :title="theme === 'dark' ? t('light') : t('dark')" @click="theme = theme === 'dark' ? 'light' : 'dark'">{{ theme === 'dark' ? '☀' : '☾' }}</button>
      </div>
    </div>

    <div v-if="view==='board'" class="board">
      <aside class="filters panel">
        <button class="filters-toggle" @click="filtersOpen = !filtersOpen">{{ filtersOpen ? '收起过滤' : '展开过滤' }}</button>
        <h2>过滤</h2>
        <div class="filters-body" v-show="filtersOpen">
        <div class="field">
          <label>年份</label>
          <select v-model="filters.year">
            <option value="">全部</option>
            <option v-for="y in years" :key="y" :value="y">{{ y }}</option>
          </select>
        </div>
        <div class="field">
          <label>城市</label>
          <select v-model="filters.cityId">
            <option value="">全部</option>
            <option v-for="c in cities" :key="c.id" :value="String(c.id)">{{ c.name }}</option>
          </select>
        </div>
        <div class="field">
          <label>类型</label>
          <select v-model="filters.kind">
            <option value="">全部</option>
            <option value="scene">景点</option>
            <option value="shop">店铺</option>
            <option value="landmark">地标</option>
          </select>
        </div>
        <div class="field">
          <label>关键词</label>
          <input v-model="filters.q" placeholder="地点或评价" />
        </div>
        <div class="field">
          <label><input type="checkbox" v-model="filters.hasMedia" /> 仅带照片/视频</label>
        </div>
        <div class="field">
          <label>新城市</label>
          <input v-model="addCityName" placeholder="城市名" @keyup.enter="addCity" />
        </div>
        <button class="primary" style="width:100%" @click="addCity">添加城市</button>
        </div>
      </aside>

      <section class="map-area panel">
        <div v-if="appLoading" class="sk-cover">
          <div class="sk-row"><i></i><i></i><i></i><i></i></div>
          <div class="sk-map"></div>
        </div>
        <div v-else-if="(dashboard.stats.cities_lit || 0) + (dashboard.stats.places || 0) + (dashboard.stats.visits || 0) > 0" class="stats">
          <div class="stat"><div class="num">{{ dashboard.stats.cities_lit || 0 }}</div><div class="cap">点亮城市</div></div>
          <div class="stat"><div class="num">{{ dashboard.stats.places || 0 }}</div><div class="cap">地点</div></div>
          <div class="stat"><div class="num">{{ dashboard.stats.visits || 0 }}</div><div class="cap">到访</div></div>
          <div class="stat"><div class="num">{{ dashboard.stats.media || 0 }}</div><div class="cap">媒体</div></div>
        </div>
        <div v-else class="empty" style="background:var(--panel);border:1px dashed var(--line);border-radius:var(--radius);margin-bottom:12px">还没有记录，先从左侧添加第一个城市吧</div>
        <div v-if="labelCards.length" class="label-stats">
          <div v-for="ls in labelCards" :key="ls.label" class="stat">
            <div class="num">{{ ls.icon }} {{ ls.count }}</div>
            <div class="cap">{{ ls.label }}</div>
          </div>
        </div>
        <div id="map" class="map"></div>
      </section>

      <aside class="detail">
        <div class="panel" style="padding:12px">
          <div class="tabs">
            <button class="tab" :class="{active: tab==='timeline'}" @click="tab='timeline'">时间轴</button>
            <button class="tab" :class="{active: tab==='places'}" @click="tab='places'">地点</button>
            <button class="tab" :class="{active: tab==='photos'}" @click="tab='photos'">照片墙</button>
          </div>
        </div>

        <div v-if="tab==='places'" class="panel" style="padding:12px">
          <h2>地点 <span class="muted">({{ places.length }})</span></h2>
          <div v-if="!places.length" class="empty">暂无已点亮的地点</div>
          <div v-for="p in places" :key="p.id" class="place-row" :class="{sel: selectedPlace && p.id===selectedPlace.id}" @click="selectPlace(p)">
            <div class="place-head">
              <span class="kind-dot" :class="'kind-'+p.kind"></span>
              <strong>{{ p.name }}</strong>
              <span class="muted">{{ KIND_LABEL[p.kind] }}</span>
              <span class="muted">{{ p.city ? '' : '' }}</span>
              <button class="icon" style="margin-left:auto" title="删除地点" @click.stop="removePlace(p)" v-html="ICON_TRASH"></button>
            </div>
            <div class="muted">{{ p.visit_count }} 次到访</div>
          </div>
        </div>

        <div v-if="tab==='timeline'" class="panel" style="padding:12px">
          <h2>时间轴 <span class="muted">({{ visits.length }})</span></h2>
          <div v-if="!visits.length" class="empty">没有匹配的记录</div>
          <div class="tl-scroll" @scroll="onTimelineScroll">
          <template v-for="g in visitsByDayLimited" :key="g.date">
            <div class="day-head">{{ g.date }} <span class="muted">· {{ g.items.length }} 条</span></div>
            <div v-for="v in g.items" :key="v.id" class="timeline-item">
              <div class="timeline-when">{{ fmtDate(v) }}</div>
              <div style="min-width:0">
                <div><strong>{{ v.place_name_snapshot }}</strong> <span class="stars">{{ stars(v.rating) }}</span></div>
                <div v-if="v.review" class="muted">{{ v.review }}</div>
                <div class="actions" style="margin-top:6px">
                  <button class="icon" title="删除" @click="removeVisit(v)" v-html="ICON_TRASH"></button>
                </div>
              </div>
            </div>
          </template>
          </div>
        </div>

        <div v-if="tab==='photos'" class="panel" style="padding:12px">
          <h2>照片墙</h2>
          <div v-if="!mediaList.length" class="empty">还没有媒体</div>
          <div class="media-grid">
            <template v-for="m in mediaList" :key="m.id">
              <a :href="m.file" target="_blank" rel="noreferrer">
                <img v-if="m.kind==='photo'" :src="m.thumb" loading="lazy" :alt="'媒体'+m.id" />
                <video v-else :src="m.file" muted preload="metadata"></video>
              </a>
              <button :style="{'grid-column':'1 / -1'}" class="muted" @click="removeMedia(m)">删除 #{{ m.id }}</button>
            </template>
          </div>
          <div v-if="allPendingMedia.length" class="muted" style="margin-top:8px">{{ allPendingMedia.length }} 条待精分，后续版本支持归位</div>
        </div>

        <div class="panel" style="padding:12px">
          <h2 v-if="selectedPlace">{{ selectedPlace.name }}</h2>
          <div v-else class="empty">先从地图或列表选择一个地点</div>
          <template v-if="selectedPlace">
            <div class="muted" style="margin-bottom:8px">{{ selectedPlace.city ? '' : '' }}到访 {{ selectedPlaceVisits.length }} 次</div>
            <div v-for="v in selectedPlaceVisits" :key="v.id" class="visit-row">
              <div class="place-head">
                <span class="stars">{{ stars(v.rating) }}</span>
                <span class="muted">{{ fmtDate(v) }}</span>
                <button class="icon" style="margin-left:auto" title="删除" @click="removeVisit(v)" v-html="ICON_TRASH"></button>
              </div>
              <div v-if="v.review" class="muted">{{ v.review }}</div>
              <div v-if="mediaOf(v.id).length" class="media-grid" style="margin-top:8px">
                <a v-for="m in mediaOf(v.id)" :key="m.id" :href="m.file" target="_blank" rel="noreferrer">
                  <img v-if="m.kind==='photo'" :src="m.thumb" loading="lazy" :alt="'媒体'+m.id" />
                  <video v-else :src="m.file" muted preload="metadata"></video>
                </a>
              </div>
            </div>

            <div style="margin-top:10px;border-top:1px solid var(--line);padding-top:10px">
              <div class="form-inline">
                <div class="field">
                  <label>日期时间</label>
                  <input type="datetime-local" v-model="visitForm.date" />
                </div>
                <div class="field">
                  <label>评分</label>
                  <select v-model.number="visitForm.rating">
                    <option :value="1">1</option>
                    <option :value="2">2</option>
                    <option :value="3">3</option>
                    <option :value="4">4</option>
                    <option :value="5">5</option>
                  </select>
                </div>
                <div class="field wide">
                  <label>评价</label>
                  <textarea v-model="visitForm.review"></textarea>
                </div>
                <div class="field wide">
                  <label>照片 / 视频</label>
                  <input type="file" multiple accept="image/*,video/*" @change="onPickFiles" />
                  <span v-if="pickedFiles.length" class="muted">{{ pickedFiles.length }} 个文件</span>
                </div>
              </div>
              <button class="primary" :disabled="busy" @click="addVisit">记录到访并上传</button>
            </div>
          </template>
        </div>

        <div v-if="selectedCityId != null && !selectedPlace" class="panel" style="padding:12px">
          <h2>新地点</h2>
          <div class="field">
            <label>地点名</label>
            <input v-model="addPlaceName" placeholder="如 宽窄巷子 / 李姐面馆" />
          </div>
          <div class="field">
            <label>类型</label>
            <select v-model="addPlaceKind">
              <option value="scene">景点</option>
              <option value="shop">店铺</option>
              <option value="landmark">地标</option>
            </select>
          </div>
          <button @click="addPlace">添加地点</button>
        </div>
      </aside>
    </div>

    <div v-else-if="view==='settings'" class="settings">
      <div class="panel">
        <h2>显示</h2>
        <div class="field">
          <label>界面语言</label>
          <select :value="lang" @change="lang = $event.target.value">
            <option value="zh">中文</option>
            <option value="en">English</option>
          </select>
        </div>
        <div class="field">
          <label style="display:flex;align-items:center;gap:8px">
            <input type="checkbox" :checked="onlineBase" @change="toggleOnlineBase()" />
            <span>在线底图（OSM 栅格）<span class="muted" style="font-size:11px;display:block">默认关；仅影响路书编辑器（首页看板固定用在线栅格）</span></span>
          </label>
        </div>
        <div class="field">
          <label style="display:flex;align-items:center;gap:8px">
            <input type="checkbox" :checked="debugMarkerCoords" @change="debugMarkerCoords = $event.target.checked" />
            <span>调试：显示标点经纬度<span class="muted" style="font-size:11px;display:block">默认开；路书编辑器里在每个「地名」输入框下方显示该标点的经纬坐标，用于定位问题</span></span>
          </label>
        </div>
      </div>
      <div class="panel">
        <h2>数据</h2>
        <div class="field"><label>数据根目录</label><input :value="'服务器本地（travel_data）'" disabled /></div>
        <div class="actions">
          <button class="primary" @click="exportBackup" v-html="ICON_DOWNLOAD + ' 导出备份'"></button>
          <label class="button" style="display:inline-flex;align-items:center;border:1px solid var(--line);border-radius:8px;padding:6px 12px;cursor:pointer">
            <span v-html="ICON_UPLOAD"></span> 恢复
            <input type="file" accept=".zip" style="display:none" @change="doRestore" />
          </label>
        </div>
        <div class="muted" style="margin-top:10px">恢复为整体覆盖，媒体文件会原样还原。</div>
      </div>
      <div class="panel" style="grid-column:1 / -1">
        <h2>离线地图数据（PBF）</h2>
        <div class="muted" style="font-size:12px;margin-bottom:8px">
          输入地名下载对应**省份**的 OSM PBF（PBF 只按省提供，如输入"成都"下载四川省）。这是底图下载的**唯一入口**，下载后可离线切瓦片。
        </div>
        <div class="form-inline">
          <div class="field" style="flex:1 1 240px">
            <label>地名（如 成都 / 北京）</label>
            <input v-model="pbfQuery" placeholder="输入地名" @keyup.enter="downloadPbfByPlace" />
          </div>
          <button class="primary" :disabled="pbfBusy || !pbfQuery.trim()" @click="downloadPbfByPlace">
            {{ pbfBusy ? '处理中…' : '下载' }}
          </button>
        </div>
        <div v-if="pbfJob.running" class="pbf-progress">
          <progress :value="pbfJob.progress" max="1"></progress>
          <span class="muted" style="font-size:12px">{{ Math.round((pbfJob.progress || 0) * 100) }}% · {{ pbfJob.message }}</span>
        </div>
        <div style="margin-top:10px">
          <div v-if="!pbfItems.length" class="empty">暂无本地 PBF</div>
          <div v-for="it in pbfItems" :key="it.rel_path" class="pbf-row">
            <div style="min-width:0">
              <strong>{{ it.name }}</strong>
              <span class="muted" style="font-size:11px;display:block">
                {{ it.province }} · {{ fmtBytes(it.size_bytes) }}<template v-if="it.bbox"> · {{ it.bbox.map((x) => x.toFixed(2)).join(', ') }}</template>
              </span>
            </div>
            <button class="button" :disabled="pbfBusy" style="margin-left:auto;font-size:12px;padding:3px 10px" title="重新下载并覆盖该 PBF" @click="updatePbf(it)">更新</button>
            <button class="icon" title="删除该 PBF" @click="deletePbf(it)" v-html="ICON_TRASH"></button>
          </div>
        </div>
      </div>
      <div class="panel">
        <h2>概览</h2>
        <div class="timeline-item" v-for="t in dashboard.recent_trips" :key="t.id">
          <div class="timeline-when">{{ (t.start && t.start.local || '').slice(0,10) }} ~ {{ (t.end && t.end.local || '').slice(0,10) }}</div>
          <div><strong>{{ t.name }}</strong></div>
        </div>
      </div>
    </div>

    <div v-else class="routebooks">
      <!-- 左右两列：左 = 新建 + 筛选（窄栏）；右 = 路书列表（点行在下发展开详情，再点折叠） -->
      <div v-if="rbView==='list'" class="rb-split">
        <div class="panel rb-create-col" style="padding:14px">
          <h2>新建路书</h2>
          <div class="field">
            <label>模式</label>
            <select v-model="rbNewMode">
              <option value="driving">自驾</option>
              <option value="cycling">骑行</option>
              <option value="walking">徒步</option>
            </select>
          </div>
          <button class="primary" :disabled="rbBusy" style="width:100%;margin-top:8px" @click="createRb">新建路书</button>
          <div class="muted" style="font-size:11px;margin-top:6px">名字自动按起终点生成，可随时在编辑器改；模式建后锁定</div>
          <h2 style="margin-top:16px">筛选</h2>
          <div class="field">
            <label>按模式</label>
            <select v-model="rbFilter">
              <option value="">全部</option>
              <option value="driving">自驾</option>
              <option value="cycling">骑行</option>
              <option value="walking">徒步</option>
            </select>
          </div>
          <div class="field" style="margin-top:6px">
            <label>距离（km，留空不限）</label>
            <div style="display:flex;gap:6px;align-items:center">
              <input v-model="rbFilterDistMin" type="number" min="0" step="1" placeholder="最小" style="width:50%" />
              <span class="muted">~</span>
              <input v-model="rbFilterDistMax" type="number" min="0" step="1" placeholder="最大" style="width:50%" />
            </div>
          </div>
        </div>
        <div class="panel rb-list-col" style="padding:14px">
          <h2>路书 <span class="muted">({{ filteredRbList.length }})</span></h2>
          <div v-if="!filteredRbList.length" class="empty">暂无路书</div>
          <!-- 点击行 → 在下发展开详情；再点同一行折叠（手风琴，一次一本） -->
          <div v-for="b in filteredRbList" :key="b.id" class="place-row rb-list-item">
            <div class="place-head rb-list-head" @click="toggleRbPreview(b)">
              <span class="rb-caret">{{ rbExpandedId === b.id ? '▾' : '▸' }}</span>
              <strong>{{ b.name }}</strong>
              <span class="muted">{{ rbModeLabel(b.mode) }}<template v-if="b.loop"> · 环线</template><template v-if="b.duration_min != null"> · 约{{ fmtDuration(b.duration_min) }}</template></span>
              <span class="muted">{{ b.mileage_km ?? '—' }} km</span>
              <span v-if="b.stats && b.stats.elevation && b.stats.elevation.difficulty" class="muted">{{ b.stats.elevation.difficulty }}</span>
              <span v-if="b.stats && b.stats.quality && b.stats.quality.stars != null" class="rb-row-stars" title="骑行路线质量评分">{{ starsToHtml(b.stats.quality.stars) }}</span>
              <button class="icon" style="margin-left:auto" title="删除路书" @click.stop="removeRb(b)" v-html="ICON_TRASH"></button>
            </div>
            <div v-if="rbExpandedId === b.id" class="rb-preview">
              <div v-if="!rbExpandedBook" class="muted" style="font-size:12px">载入中…</div>
              <div v-else class="rb-preview-grid">
                <!-- 左：路线图（同编辑器的本地矢量底图，静态小地图）+ 信息行 -->
                <div class="rb-preview-info">
                  <div v-if="rbExpandedThumbGeom" class="rb-thumb">
                    <div v-if="rbExpandedThumb" v-html="rbExpandedThumb" style="height:220px"></div>
                    <div v-else id="rb-thumb-map" style="height:220px;border-radius:8px;overflow:hidden"></div>
                  </div>
                  <div v-else class="muted" style="font-size:12px;padding:6px 0">（无已存几何，画不出路线图）</div>
                  <!-- 表头已有的模式/里程/时长/星标不再重复；此处只留表头没有的信息 -->
                  <div class="rb-preview-row" v-if="rbExpandedBook.points && rbExpandedBook.points.length"><span>{{ rbExpandedBook.loop ? '环形起点' : '起点' }}</span><span>{{ rbExpandedBook.points[0].name || '未命名' }}</span></div>
                  <div class="rb-preview-row" v-if="rbExpandedBook.loop_center"><span>环绕中心</span><span>{{ rbExpandedBook.loop_center.name || '未命名' }}</span></div>
                  <div class="rb-preview-row" v-if="!rbExpandedBook.loop && rbExpandedBook.points && rbExpandedBook.points.length >= 2"><span>终点</span><span>{{ rbExpandedBook.points[rbExpandedBook.points.length-1].name || '未命名' }}</span></div>
                  <div class="rb-preview-row" v-if="rbExpandedWaypoints.length"><span>途经点</span><span>{{ rbExpandedWaypoints.join(' → ') }}</span></div>
                  <div class="rb-preview-row" v-if="rbExpandedStops.length"><span>停靠</span><span>{{ rbExpandedStops.join('、') }}</span></div>
                  <div class="rb-preview-row" v-if="rbExpandedLandmarks.length"><span>沿途关键点</span><span>{{ rbExpandedLandmarks.map(kp => kp.name).join(' · ') }}</span></div>
                  <div class="rb-preview-row"><span>更新时间</span><span>{{ fmtEpochMin(rbExpandedBook.updated_epoch) }}</span></div>
                </div>
                <!-- 右：海拔剖面（选中才拉：详情 / 剖面两请求各自降级；星标已在表头展示，不再重复） -->
                <div class="rb-preview-elev" style="min-width:0">
                  <template v-if="rbExpandedElev && rbExpandedElev.svg">
                    <div class="rb-elev-svg" v-html="rbExpandedElev.svg"></div>
                    <div class="rb-seg-totals muted" style="font-size:12px;margin-top:4px">{{ rbExpandedElev.text }}</div>
                  </template>
                  <div v-else-if="rbExpandedProfile" class="muted" style="font-size:12px;padding:6px 0">{{ (rbExpandedElev && rbExpandedElev.text) || '海拔未取得（本机无本地 DEM 且在线反查不可用/未开启）' }}</div>
                  <div v-else-if="rbExpandedProfile === false" class="muted" style="font-size:12px;padding:6px 0">暂无海拔数据（该路书没有已存几何线，或剖面请求失败）</div>
                  <div v-else class="muted" style="font-size:12px;padding:6px 0">海拔剖面载入中…</div>
                </div>
              </div>
              <div class="actions" style="margin-top:8px">
                <button class="primary" @click="openRb(b.id)">打开编辑</button>
                <button class="sec" v-html="ICON_DOWNLOAD + ' 导出 GPX'" @click="exportRbGpx(b)"></button>
                <button class="sec" :disabled="rbBusy" @click="duplicateRb(b)">复制新建</button>
                <button class="sec" @click="removeRb(b)">删除</button>
              </div>
            </div>
          </div>
        </div>
      </div>

      <div v-else class="rb-editor" style="display:flex;flex-wrap:wrap;gap:14px;padding:14px">
        <div class="panel" style="padding:14px;flex:1 1 100%">
          <div class="tabs">
            <button class="tab" @click="backToRbList">← 返回列表</button>
            <span style="margin-left:auto" class="muted">{{ rbEditor.id ? '#'+rbEditor.id : '新建' }}</span>
          </div>
          <div class="form-inline" style="margin-top:10px">
            <div class="field" style="flex:1 1 260px">
              <label>名称</label>
              <div style="display:flex;gap:6px">
                <input :value="rbEditor.name" placeholder="留空则按起终点自动命名" style="flex:1;min-width:120px"
                       @input="rbSet({type:'setName',name:$event.target.value})" />
                <button class="sec" style="height:34px;flex:0 0 auto" title="按起终点/类型/模式重新生成默认名" @click="rbAutoName(true)">自动取名</button>
              </div>
              <span v-if="!rbEditor.nameManual" class="muted" style="font-size:11px;display:block">当前为自动命名：起终点/模式变化会跟着改；输入名字后即固定为手动</span>
            </div>
            <div class="field">
              <label>模式</label>
              <span class="muted" style="line-height:32px">{{ rbModeLabel(rbEditor.mode) }}（新建时确定，锁定）</span>
            </div>
            <div class="field" title="环线模式：起终点合并为单锚点；无途经点时须先设「环绕中心」才规划（绕该点成环）">
              <label>环线</label>
              <label style="display:flex;align-items:center;gap:6px;line-height:32px">
                <input type="checkbox" :checked="rbEditor.loopMode" @change="rbSet({type:'setLoopMode', on: $event.target.checked})" />
                <span class="muted" style="font-size:12px">{{ rbEditor.loopMode ? '已开启（起点 + 环绕中心；可选途经点）' : '关闭' }}</span>
              </label>
            </div>
            </div>
          <div class="muted" style="margin-top:8px;font-size:12px">
            {{ rbEditor.drawMode ? '手绘中：点击地图加顶点' : '点击地图自动落入起点→终点→途经；拖动标记可微调；亦可下方面板手动填坐标' }}
            <template v-if="rbEditor.source==='override'"> · 当前为手绘覆盖线（规划不会覆盖）</template>
            <template v-else> · 当前为引擎线</template>
          </div>
          <div v-if="rbEditor.error"
               style="margin-top:8px;font-size:12px;line-height:1.5;color:#92400e;background:#fef3c7;border:1px solid #fcd34d;border-radius:6px;padding:6px 9px">
            ⚠ {{ rbEditor.error }}
          </div>
        </div>

        <!-- 左列：起点 → 途经点 → 终点 纵向自上而下；与右列地图左右并排 -->
        <div class="panel rb-points-col" style="padding:14px;flex:1 1 360px;min-width:300px">
          <!-- 起点 -->
          <div class="rb-endpoint" :class="{empty: !rbEditor.points.length}">
            <div class="rb-endpoint-head">
              <span class="rb-tag start">{{ rbEditor.loopMode ? '环形起点' : '起点' }}</span>
              <span v-if="rbEditor.points.length && (rbEditor.points[0].candidates || []).length" class="muted" style="font-size:11px;color:var(--warn)">待选候选</span>
              <span v-else-if="rbEditor.points.length && rbEditor.points[0].searching" class="muted" style="font-size:11px;color:var(--accent)">在线搜索中...</span>
              <span v-else-if="rbEditor.points.length && rbEditor.points[0].hasCoords" class="muted" style="font-size:11px">✓ 已定位</span>
              <span v-else-if="rbEditor.points.length" class="muted" style="font-size:11px;color:var(--warn)">未匹配，请用地图选点</span>
              <button v-if="rbEditor.points.length" class="icon" style="margin-left:auto" title="清空起点（第二点升为起点）" @click="rbSet({type:'clearEndpoint',which:'start'}); patchRbPoints()" v-html="ICON_TRASH"></button>
            </div>
            <input
              class="rb-name-input"
              :value="rbEditor.points.length ? rbEditor.points[0].name : ''"
              placeholder="输入地名（当前城市下匹配）或点击地图"
              @focus="focusRbPoint('start')"
              @blur="focusRbPoint(null)"
              @change="setRbPointName(0, $event, 'start')"
            />
            <div v-if="debugMarkerCoords && rbEditor.points.length && rbEditor.points[0].hasCoords" class="rb-coord-line">{{ fmtCoord(rbEditor.points[0].lat, rbEditor.points[0].lng) }}</div>
            <div v-if="rbEditor.points.length && (rbEditor.points[0].candidates || []).length" class="rb-candidates">
              <button v-for="c in (rbEditor.points[0].candidates || [])" :key="c.id" class="rb-cand" @click="pickRbCandidate(0, c)" :title="c.display || c.name">
                <span class="rb-cand-name">{{ c.name }} <span v-if="c.kind" class="muted rb-cand-tag">{{ KIND_LABEL[c.kind] || '' }}</span></span>
                <span v-if="c.display && c.display !== c.name" class="rb-cand-display muted">{{ c.display }}</span>
              </button>
            </div>
          </div>

          <!-- 环绕中心（环线模式）：设"要被环包围的点"→ 绕该中心扫出一圈路网环（绕景区/环湖）。
               查看已保存书时隐藏（rbShowLoopCenter）；新建草稿或有改动才显示。 -->
          <div v-if="rbShowLoopCenter" class="rb-endpoint"
               :class="{empty: !(rbEditor.loopCenter && rbEditor.loopCenter.hasCoords)}">
            <div class="rb-endpoint-head">
              <span class="rb-tag" style="background:var(--accent)">环绕中心</span>
              <span v-if="rbEditor.loopCenter && rbEditor.loopCenter.hasCoords" class="muted" style="font-size:11px">✓ 已定位</span>
              <span v-else-if="rbEditor.loopCenter" class="muted" style="font-size:11px;color:var(--warn)">未匹配，请用地图选点</span>
              <button v-if="rbEditor.loopCenter" class="icon" style="margin-left:auto" title="清除环绕中心" @click="clearRbLoopCenter" v-html="ICON_TRASH"></button>
            </div>
            <input
              class="rb-name-input"
              :value="rbEditor.loopCenter ? rbEditor.loopCenter.name : ''"
              placeholder="点地图选湖心/景区中心，或输入地名（无途经点时必填）"
              @focus="focusRbPoint('center')"
              @blur="focusRbPoint(null)"
              @change="setRbLoopCenterName($event)"
            />
            <div v-if="debugMarkerCoords && rbEditor.loopCenter && rbEditor.loopCenter.hasCoords" class="rb-coord-line">{{ fmtCoord(rbEditor.loopCenter.lat, rbEditor.loopCenter.lng) }}</div>
            <div v-if="rbEditor.loopCenter && (rbEditor.loopCenter.candidates || []).length" class="rb-candidates">
              <button v-for="c in rbEditor.loopCenter.candidates" :key="c.id" class="rb-cand" @click="pickRbLoopCenterCandidate(c)" :title="c.display || c.name">
                <span class="rb-cand-name">{{ c.name }}</span>
              </button>
            </div>
            <div class="muted" style="font-size:11px;margin-top:4px">设了中心 → 绕该点扫出一圈路网环（绕景区/环湖）；无途经点时必填，加了途经点则可不设（按途经点勾勒闭合链）。</div>
          </div>

          <!-- 途经点列表 -->
          <div class="rb-waypoints-block">
            <div class="rb-waypoints-head">
              <h2 style="margin:0;font-size:14px">途经点 <span class="muted">({{ rbEditor.loopMode ? Math.max(0, rbEditor.points.length - 1) : Math.max(0, rbEditor.points.length - 2) }})</span></h2>
              <button class="primary rb-add-wp" style="margin-left:auto" :class="{pending: rbPendingAdd}" @click="addRbWaypoint">{{ rbPendingAdd ? '选点中…（再点取消）' : '+ 添加途经点' }}</button>
            </div>
            <div v-if="rbPendingAdd" class="rb-pending-hint">在地图上点击选点添加途经点；也可在下方填入地名</div>
            <div class="actions" style="margin-bottom:8px" v-if="rbEditor.overrideGeo || true">
              <button class="sec" @click="rbSet({type:'setDrawMode',on:!rbEditor.drawMode})">手绘覆盖线</button>
              <button class="sec" v-if="rbEditor.overrideGeo" @click="applyOverrideRb">应用覆盖线</button>
              <button class="sec" v-if="rbEditor.overrideGeo" @click="clearOverrideRb">清除覆盖线</button>
            </div>
            <div v-if="rbEditor.loopMode ? rbEditor.points.length <= 1 : rbEditor.points.length <= 2" class="empty">尚无途经点，点"+ 添加途经点"后在地图选点，或输入地名</div>
            <div v-for="(p,i) in (rbEditor.loopMode ? rbEditor.points.slice(1) : rbEditor.points.slice(1, -1))" :key="p.id" class="place-row rb-waypoint-row"
                 @dragover.prevent @drop.prevent="onWpDrop(i+1, $event)">
              <div class="place-head">
                <span class="rb-wp-drag" draggable="true" title="拖拽调整顺序" @dragstart="onWpDragStart(i+1, $event)">⋮⋮</span>
                <span class="muted">途经 {{ i+1 }}</span>
                <input :value="p.name" placeholder="地名（当前城市下匹配）" style="flex:1;min-width:60px"
                   @focus="focusRbPoint('point', p.id)" @blur="focusRbPoint(null)"
                   @change="setRbPointName(i+1, $event)" />
                <button class="icon" title="删除途经点" @click="removeRbPoint(p)" v-html="ICON_TRASH"></button>
              </div>
              <div v-if="debugMarkerCoords && p.hasCoords" class="rb-coord-line">{{ fmtCoord(p.lat, p.lng) }}</div>
              <span v-if="!p.hasCoords && !(p.candidates || []).length && p.searching" class="muted" style="font-size:11px;color:var(--accent)">在线搜索中...</span>
              <span v-else-if="!p.hasCoords && !(p.candidates || []).length" class="muted" style="font-size:11px;color:var(--warn)">未匹配，请用地图选点</span>
              <div v-if="(p.candidates || []).length" class="rb-candidates">
                <button v-for="c in (p.candidates || [])" :key="c.id" class="rb-cand" @click="pickRbCandidate(i+1, c)" :title="c.display || c.name">
                  <span class="rb-cand-name">{{ c.name }} <span v-if="c.kind" class="muted rb-cand-tag">{{ KIND_LABEL[c.kind] || '' }}</span></span>
                  <span v-if="c.display && c.display !== c.name" class="rb-cand-display muted">{{ c.display }}</span>
                </button>
              </div>
              <select :value="p.stopType || ''" style="width:100%;margin-top:4px" @change="rbSetStopType(p,$event)">
                <option value="">无停靠</option>
                <option value="charging">充电</option>
                <option value="fuel">加油</option>
                <option value="scene">景点</option>
                <option value="lodging">食宿</option>
              </select>
            </div>
          </div>

          <!-- 终点（环线模式：只读"回到起点"，无独立输入） -->
          <div v-if="rbEditor.loopMode" class="rb-endpoint" style="opacity:.75">
            <div class="rb-endpoint-head"><span class="rb-tag end">回到起点</span></div>
            <span class="muted" style="font-size:12px;display:block;padding:8px 0">环线闭合于此锚点（点上方"规划"按环线模式生成；如需换锚点改"环形起点"）</span>
          </div>
          <div v-else class="rb-endpoint" :class="{empty: rbEditor.points.length < 2}">
            <div class="rb-endpoint-head">
              <span class="rb-tag end">终点</span>
              <span v-if="rbEditor.points.length >= 2 && (rbEditor.points[rbEditor.points.length-1].candidates || []).length" class="muted" style="font-size:11px;color:var(--warn)">待选候选</span>
              <span v-else-if="rbEditor.points.length >= 2 && rbEditor.points[rbEditor.points.length-1].searching" class="muted" style="font-size:11px;color:var(--accent)">在线搜索中...</span>
              <span v-else-if="rbEditor.points.length >= 2 && rbEditor.points[rbEditor.points.length-1].hasCoords" class="muted" style="font-size:11px">✓ 已定位</span>
              <span v-else-if="rbEditor.points.length >= 2" class="muted" style="font-size:11px;color:var(--warn)">未匹配，请用地图选点</span>
              <button v-if="rbEditor.points.length >= 2" class="icon" style="margin-left:auto" title="清空终点" @click="rbSet({type:'clearEndpoint',which:'end'}); patchRbPoints()" v-html="ICON_TRASH"></button>
            </div>
            <input
              class="rb-name-input"
              :value="rbEditor.points.length >= 2 ? rbEditor.points[rbEditor.points.length-1].name : ''"
              placeholder="输入地名（当前城市下匹配）或点击地图"
              @focus="focusRbPoint('end')"
              @blur="focusRbPoint(null)"
              @change="setRbPointName(rbEditor.points.length - 1, $event, 'end')"
            />
            <div v-if="debugMarkerCoords && rbEditor.points.length >= 2 && rbEditor.points[rbEditor.points.length-1].hasCoords" class="rb-coord-line">{{ fmtCoord(rbEditor.points[rbEditor.points.length-1].lat, rbEditor.points[rbEditor.points.length-1].lng) }}</div>
            <div v-if="rbEditor.points.length >= 2 && (rbEditor.points[rbEditor.points.length-1].candidates || []).length" class="rb-candidates">
              <button v-for="c in (rbEditor.points[rbEditor.points.length-1].candidates || [])" :key="c.id" class="rb-cand" @click="pickRbCandidate(rbEditor.points.length - 1, c)" :title="c.display || c.name">
                <span class="rb-cand-name">{{ c.name }} <span v-if="c.kind" class="muted rb-cand-tag">{{ KIND_LABEL[c.kind] || '' }}</span></span>
                <span v-if="c.display && c.display !== c.name" class="rb-cand-display muted">{{ c.display }}</span>
              </button>
            </div>
          </div>
        </div>

        <div class="panel" style="padding:0;flex:1 1 58%;min-width:320px;position:relative">
          <div id="rb-map" class="map" style="height:480px;border-radius:8px;overflow:hidden"></div>
          <!-- 规划中提示（浮在地图上方居中，自动生成备选时短暂出现） -->
          <div v-if="rbBusy" style="position:absolute;left:50%;top:12px;transform:translateX(-50%);z-index:3;font-size:12px;line-height:1;padding:6px 14px;border-radius:14px;background:rgba(37,99,235,.92);color:#fff;box-shadow:0 1px 4px rgba(0,0,0,.3);pointer-events:none">
            规划中…
          </div>
          <!-- 底图切换（本地离线矢量 ↔ 在线 OSM 栅格）：默认本地；与设置页开关联动 -->
          <button @click="toggleOnlineBase()" style="position:absolute;left:10px;bottom:12px;z-index:2;font-size:12px;padding:4px 10px;border-radius:4px;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.25)">
            {{ onlineBase ? '底图·在线' : '底图·本地' }}
          </button>
          <!-- 地图内嵌图例：默认隐藏，点击"图例"开关显示（描表达式瓦片图层配色） -->
          <button class="rb-legend-btn" @click="rbShowLegend = !rbShowLegend" style="position:absolute;left:86px;bottom:25px;z-index:2;font-size:12px;padding:4px 10px;border-radius:4px;background:#fff;box-shadow:0 1px 3px rgba(0,0,0,.25)">
            {{ rbShowLegend ? '收起图例' : '图例' }}
          </button>
          <div v-if="rbShowLegend" class="rb-legend" style="position:absolute;left:10px;bottom:64px;z-index:2;font-size:11px;line-height:1.9;background:rgba(255,255,255,.94);border-radius:6px;box-shadow:0 1px 4px rgba(0,0,0,.25);padding:8px 12px">
            <span><i style="display:inline-block;width:12px;height:4px;background:#8b897f;vertical-align:middle;margin-right:6px"></i>主干道 / 高速</span><br>
            <span><i style="display:inline-block;width:12px;height:4px;background:#b5b3ac;vertical-align:middle;margin-right:6px"></i>次干道</span><br>
            <span><i style="display:inline-block;width:12px;height:4px;background:#d6d4cf;vertical-align:middle;margin-right:6px"></i>支路 / 小路</span><br>
            <span><i style="display:inline-block;width:12px;height:4px;border-top:2px dashed #b8b8b8;vertical-align:middle;margin-right:6px"></i>行政边界</span><br>
            <span><i style="display:inline-block;width:12px;height:8px;background:#a9d3e8;vertical-align:middle;margin-right:6px"></i>水体</span><br>
            <span><i style="display:inline-block;width:12px;height:8px;background:#e6ecd9;vertical-align:middle;margin-right:6px"></i>绿地 / 耕地</span><br>
            <span><i style="display:inline-block;width:12px;height:8px;color:#3f3f3a;vertical-align:middle;margin-right:6px;font-style:normal">Aa</i>地名标注</span>
          </div>
          <!-- 备选路线：点地图线路或此处行即可切换当前选择（同步海拔/里程）；相同路段实心浅绿、差异路段半透明浅绿 -->
          <div v-if="(rbEditor.routeCandidates || []).length > 1" class="rb-seg-panel" style="bottom:4px">
            <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
              <button v-for="(c, i) in rbEditor.routeCandidates" :key="i" class="sec"
                :style="{padding:'2px 8px',fontSize:'12px', borderColor: rbEditor.selectedCandidateIdx===i ? '#16a34a' : '', background: rbEditor.selectedCandidateIdx===i ? '#f0fdf4' : ''}"
                @click="selectRbCandidate(i)" title="切换到该线路">
                {{ rbEditor.loopMode ? '环线 #' + (i + 1) : (i === 0 ? '默认线' : '备选 #' + i) }}：{{ c.distanceKm }} km · 约{{ fmtDuration(c.timeMin) }}
              </button>
            </div>
            <div class="muted" style="font-size:11px;margin-top:4px">点地图上的线路或点此处即可切换当前选择；相同路段实心浅绿、差异路段半透明浅绿</div>
          </div>
          <div v-if="rbLastAddedId != null" class="rb-undo-toast">
            已添加点 #{{ rbLastAddedId }}
            <button class="primary" @click="undoRbLastAdd">撤销</button>
          </div>
          <!-- 路径段选中/微调面板 -->
          <div v-if="rbSegDraft" class="rb-seg-panel rb-seg-panel-attn">
            微调段 #{{ rbSegDraft.key }}：点击地图上的道路即选中该道路（已选 {{ rbSegDraft.coords.length }} 个路网点；可继续点击选更多路）
            <button class="primary" @click="commitRbSegDraft">结束选路</button>
            <button @click="rbSegCancelDraft">取消</button>
          </div>
          <div v-else-if="rbSelSegKey" class="rb-seg-panel">
            已选路径段 #{{ rbSelSegKey }}
            <span class="muted" style="font-size:12px">{{ (rbEditor.manualSegments || {})[rbSelSegKey] ? '已选路段，可继续选或删除' : '引擎段，可点击选路' }}</span>
            <button class="primary" @click="rbSegDraftToggle">选路微调</button>
            <button v-if="(rbEditor.manualSegments || {})[rbSelSegKey]" class="sec" @click="removeRbSeg(rbSelSegKey)">删除该段选路</button>
          </div>
        </div>

        <!-- 海拔剖面（平滑曲线）+ 爬坡单元（左右排列，点行高亮地图/加深曲线色带） -->
        <div v-if="rbElevProfile && elevSvgHtml" class="panel" style="padding:14px;flex:1 1 100%">
          <h2>海拔剖面与爬坡单元 <span class="muted" style="font-size:12px">(曲线上的 ①② 对应右侧爬坡单元 · 点行高亮地图)</span></h2>
          <div style="display:flex;gap:14px;flex-wrap:wrap;align-items:flex-start">
            <div style="flex:1 1 360px;min-width:300px">
              <div v-html="elevSvgHtml.svg"></div>
              <div class="rb-seg-totals muted" style="margin-top:6px">{{ elevSvgHtml.text }}</div>
              <div v-if="rbQuality" style="margin-top:8px;display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <span style="font-weight:600">骑行质量</span>
                <span v-html="rbStarsHtml"></span>
                <span class="muted" style="font-size:12px" v-if="rbQuality.overall != null">
                  综合 {{ rbQuality.overall }} / 5 · 置信度 {{ Math.round(rbQuality.confidence * 100) }}%
                </span>
                <span v-for="chip in rbQualityChips" :key="chip.key" class="rb-qchip">
                  {{ chip.label }} {{ chip.score }}
                </span>
              </div>
              <div v-if="rbQuality && rbQuality.notes && rbQuality.notes.length"
                   class="muted" style="margin-top:4px;font-size:12px">
                {{ rbQuality.notes.join(' · ') }}
              </div>
            </div>
            <div style="flex:0 1 340px;min-width:260px">
              <div v-if="rbClimbs.length" style="display:flex;flex-direction:column;gap:4px">
                <button v-for="(c, i) in rbClimbs" :key="i" @click="focusRbClimb(i)"
                  class="sec"
                  :style="{textAlign:'left',display:'flex',flexDirection:'column',gap:'2px',alignItems:'stretch',padding:'5px 9px',fontSize:'12px',lineHeight:'1.5',borderColor: rbClimbHlIdx===i ? '#e11d48' : '', background: rbClimbHlIdx===i ? '#fff1f2' : ''}"
                  :title="c.d0_km + '–' + c.d1_km + ' km 点击高亮'">
                  <span style="display:flex;gap:8px;align-items:center;white-space:nowrap">
                    <span style="font-weight:600;color:#e11d48">{{ i + 1 }}</span>
                    <span>{{ c.d0_km }}–{{ c.d1_km }} km</span>
                    <span style="margin-left:auto">{{ c.level }}</span>
                  </span>
                  <span class="muted" style="font-size:11px;white-space:nowrap">{{ c.len_km }} km · ↑{{ c.asc_m }} m · {{ c.avg_grade_pct }}% 均 · max {{ c.max_grade_pct }}%</span>
                </button>
              </div>
              <div v-else class="muted" style="font-size:12px">无显著爬坡（净爬升 ≥30m 且 长度 ≥0.5km）</div>
            </div>
          </div>
        </div>

        <!-- 保存/GPX 固定收在编辑器最底部（海拔/评分之后），不再夹在地图与剖面之间 -->
        <div class="actions" style="flex:1 1 100%;display:flex;gap:8px;flex-wrap:wrap;margin-top:2px">
          <button class="primary" :disabled="rbBusy" @click="saveRb">保存</button>
          <button v-html="ICON_DOWNLOAD+' GPX'" @click="exportRbGpx(rbEditor)"></button>
          <span v-if="rbRegionStatus" class="muted" style="font-size:11px;margin-left:auto;max-width:60%">{{ rbRegionStatus }}</span>
        </div>
      </div>
    </div>

    <div v-if="toastMsg" class="toast">{{ toastMsg }}</div>
  `,
}).mount("#app");
