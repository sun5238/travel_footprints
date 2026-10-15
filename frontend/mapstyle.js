// 底图样式：参照 OpenStreetMap Carto（默认 OSM 渲染风格）的配色规范——
// 面 Areas / 线 Lines / 符号 Symbols 三类都按 OSM Carto 来。
// 规范页：https://wiki.openstreetmap.org/wiki/OpenStreetMap_Carto/{Areas,Lines,Symbols}
// （wiki 的色块是 PNG 图，取不到十六进制；此处用 openstreetmap-carto 的公认调色板。）
//
// 数据源是我们的 tilemaker OpenMapTiles schema 切片（region.pmtiles）：层
// landcover/landuse/park/water/waterway/building/boundary/transportation/subclass/poi/place。
//
// 供 app.js（首页 + 路书）与 worldcover-demo.html 共用，避免两处样式漂移。

const OSM = {
  land: "#f2efe9",           // 陆地基色
  water: "#aad3df",          // 水域
  waterLine: "#aad3df",
  building: "#d9d0c9",
  buildingLine: "#c0b8b0",
  boundary: "#9e9ed6",       // 行政界（紫）
  rail: "#707070",
};

// ---- 面 Areas：landcover / landuse / park ----
const LANDCOVER_COLOR = [
  "match", ["get", "class"],
  "wood", "#add19e",
  "grass", "#cdebb0",
  "farmland", "#eef0d5",
  "sand", "#f5e9c6",
  "wetland", "#cdebb0",
  "rock", "#eee5dc",
  "ice", "#ddecec",
  "rgba(0,0,0,0)",           // 其余不填
];

const LANDUSE_COLOR = [
  "match", ["get", "class"],
  "residential", "#e0dfdf",
  "commercial", "#f2dad9",
  "retail", "#f2dad9",
  "industrial", "#ebdbe8",
  "railway", "#ebdbe8",
  "garages", "#ebdbe8",
  "quarry", "#ebdbe8",
  "cemetery", "#aacbaf",
  "grave_yard", "#aacbaf",
  "hospital", "#f0f0f0",
  "school", "#f0f0f0",
  "university", "#f0f0f0",
  "college", "#f0f0f0",
  "kindergarten", "#f0f0f0",
  "pitch", "#aae0cb",
  "stadium", "#aae0cb",
  "track", "#aae0cb",
  "playground", "#f0f0e8",
  "theme_park", "#c8facc",
  "zoo", "#c8facc",
  "rgba(0,0,0,0)",
];

// ---- 线 Lines：道路 fill/casing（OSM Carto 公路配色）----
// [class, 填色, 描边色, z10 宽, z14 宽, 描边增量, 虚线?]
const ROADS = [
  ["motorway", "#f0b6c1", "#e08a9e", 3.2, 9.0, 1.6, null],
  ["trunk", "#f9b29c", "#c84e2f", 2.6, 7.5, 1.5, null],
  ["primary", "#fcd6a4", "#a06b00", 2.2, 6.5, 1.4, null],
  ["secondary", "#f7fabf", "#707d05", 1.6, 5.2, 1.3, null],
  ["tertiary", "#ffffff", "#8f8f8f", 1.1, 3.8, 1.2, null],
  ["minor", "#ffffff", "#cfcfcf", 0.7, 2.8, 1.1, null],
  ["service", "#ffffff", "#cfcfcf", 0.5, 1.8, 1.0, null],
  ["track", "#ffffff", "#996600", 0.5, 1.6, 1.0, [2, 1.6]],
];

const WIDTH = (z10, z14) => ["interpolate", ["linear"], ["zoom"], 10, z10, 14, z14];

function roadLayers() {
  const out = [];
  // 描边先画（在填充之下），再把填充叠上，形成 OSM Carto 的"夹心"观感
  for (const [cls, , casing, w10, w14, delta, dash] of ROADS) {
    out.push({
      id: `osm-road-${cls}-casing`,
      type: "line",
      source: "region",
      "source-layer": "transportation",
      filter: ["==", ["get", "class"], cls],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": casing,
        "line-width": WIDTH(w10 + delta, w14 + delta),
        ...(dash ? { "line-dasharray": dash } : {}),
      },
    });
  }
  for (const [cls, fill, , w10, w14, , dash] of ROADS) {
    out.push({
      id: `osm-road-${cls}`,
      type: "line",
      source: "region",
      "source-layer": "transportation",
      filter: ["==", ["get", "class"], cls],
      layout: { "line-cap": "round", "line-join": "round" },
      paint: {
        "line-color": fill,
        "line-width": WIDTH(w10, w14),
        ...(dash ? { "line-dasharray": dash } : {}),
      },
    });
  }
  return out;
}

function makeBaseStyle(bgLayerId = "bg") {
  const layers = [
    { id: bgLayerId, type: "background", paint: { "background-color": OSM.land } },
    // 在线 OSM 栅格（可选底图，默认隐藏）
    {
      id: "base-online", type: "raster", source: "online",
      layout: { visibility: "none" }, paint: { "raster-opacity": 1 },
    },
    // ---- 面 ----
    {
      id: "osm-landcover", type: "fill", source: "region", "source-layer": "landcover",
      paint: { "fill-color": LANDCOVER_COLOR, "fill-opacity": 0.85 },
    },
    {
      id: "osm-landuse", type: "fill", source: "region", "source-layer": "landuse",
      paint: { "fill-color": LANDUSE_COLOR, "fill-opacity": 0.8 },
    },
    {
      id: "osm-park", type: "fill", source: "region", "source-layer": "park",
      paint: { "fill-color": "#c8facc", "fill-opacity": 0.8 },
    },
    {
      id: "osm-water", type: "fill", source: "region", "source-layer": "water",
      paint: { "fill-color": OSM.water },
    },
    // ---- 线：水系 / 建筑 / 行政界 ----
    {
      id: "osm-waterway", type: "line", source: "region", "source-layer": "waterway",
      filter: ["!=", ["get", "class"], "dam"],
      paint: {
        "line-color": OSM.waterLine,
        "line-width": ["interpolate", ["linear"], ["zoom"], 10, 0.5, 14, 2.2],
      },
    },
    {
      id: "osm-building", type: "fill", source: "region", "source-layer": "building",
      paint: { "fill-color": OSM.building, "fill-opacity": 0.85 },
    },
    {
      id: "osm-building-outline", type: "line", source: "region", "source-layer": "building",
      paint: { "line-color": OSM.buildingLine, "line-width": 0.4, "line-opacity": 0.6 },
    },
    {
      id: "osm-boundary", type: "line", source: "region", "source-layer": "boundary",
      layout: { "line-join": "round" },
      paint: {
        "line-color": OSM.boundary,
        "line-width": ["case", ["<=", ["get", "admin_level"], 2], 1.6, ["<=", ["get", "admin_level"], 4], 1.2, 0.9],
        "line-dasharray": [3, 1.8],
        "line-opacity": 0.9,
      },
    },
    // ---- 线：道路 / 铁路 / 步道 ----
    ...roadLayers(),
    // 骑行禁行：bicycle=no / access=no|private（且非 bicycle=yes）/ motorway 默认禁骑。
    // （trunk=国道**可骑**，故不再标红；骑行路权表已放开 trunk。）
    // 红色虚线压在路面上，提醒"看着能走 ≠ 允许骑"。（路由本身已避开，这里只做视觉）
    {
      id: "osm-road-nobike", type: "line", source: "region", "source-layer": "transportation",
      filter: ["any",
        ["==", ["get", "bicycle"], "no"],
        ["==", ["get", "class"], "motorway"],
        ["all",
          ["in", ["get", "access"], ["literal", ["no", "private"]]],
          ["!=", ["get", "bicycle"], "yes"],
        ],
      ],
      layout: { "line-cap": "butt" },
      paint: {
        "line-color": "#b08a8a",
        "line-width": WIDTH(0.8, 2.0),
        "line-dasharray": [2, 2.4],
        "line-opacity": 0.7,
      },
    },
    {
      id: "osm-rail", type: "line", source: "region", "source-layer": "transportation",
      filter: ["==", ["get", "class"], "rail"],
      paint: { "line-color": OSM.rail, "line-width": WIDTH(0.5, 1.4), "line-dasharray": [3, 3], "line-opacity": 0.8 },
    },
    {
      id: "osm-path-cycleway", type: "line", source: "region", "source-layer": "transportation",
      filter: ["all", ["==", ["get", "class"], "path"], ["==", ["get", "subclass"], "cycleway"]],
      layout: { "line-cap": "round" },
      paint: { "line-color": "#0000ff", "line-width": WIDTH(0.6, 1.8), "line-dasharray": [2, 1.6], "line-opacity": 0.85 },
    },
    {
      id: "osm-path", type: "line", source: "region", "source-layer": "transportation",
      filter: ["all", ["==", ["get", "class"], "path"], ["!=", ["get", "subclass"], "cycleway"]],
      layout: { "line-cap": "round" },
      paint: { "line-color": "#b8a888", "line-width": WIDTH(0.5, 1.4), "line-dasharray": [1.6, 1.4], "line-opacity": 0.8 },
    },
    // ---- 符号 Symbols：POI 只显示名称（不要裸点；无图标 sprite）----
    {
      id: "osm-poi-label", type: "symbol", source: "region", "source-layer": "poi",
      minzoom: 14,
      filter: ["<=", ["get", "rank"], 10],
      layout: {
        "text-field": ["coalesce", ["get", "name"], ["get", "name:latin"]],
        "text-font": ["Hiragino Sans GB W3"],
        "text-size": 11,
        "text-max-width": 8,
        "text-allow-overlap": false,
        "text-optional": true,
      },
      paint: { "text-color": "#4a4a4a", "text-halo-color": "rgba(255,255,255,0.9)", "text-halo-width": 1.1 },
    },
    // ---- 注记 ----
    {
      id: "osm-place", type: "symbol", source: "region", "source-layer": "place",
      filter: ["in", ["get", "class"], ["literal", ["city", "town", "village", "suburb", "quarter", "neighbourhood"]]],
      layout: {
        "text-field": ["coalesce", ["get", "name"], ["get", "name:latin"]],
        "text-font": ["Hiragino Sans GB W3"],
        "text-size": ["interpolate", ["linear"], ["zoom"], 8, 11, 12, 13, 14, 16],
        "text-allow-overlap": false,
      },
      paint: { "text-color": "#333333", "text-halo-color": "rgba(255,255,255,0.85)", "text-halo-width": 1.2 },
    },
    {
      id: "osm-road-label", type: "symbol", source: "region", "source-layer": "transportation_name",
      minzoom: 13,
      layout: {
        "symbol-placement": "line",
        "text-field": ["coalesce", ["get", "name"], ["get", "name:latin"]],
        "text-font": ["Hiragino Sans GB W3"],
        "text-size": 10,
      },
      paint: { "text-color": "#444444", "text-halo-color": "rgba(255,255,255,0.9)", "text-halo-width": 1.1 },
    },
    {
      id: "osm-water-label", type: "symbol", source: "region", "source-layer": "water_name",
      layout: { "text-field": ["coalesce", ["get", "name"], ["get", "name:latin"]], "text-font": ["Hiragino Sans GB W3"], "text-size": 11 },
      paint: { "text-color": "#5a92a8", "text-halo-color": "rgba(255,255,255,0.8)", "text-halo-width": 1.1 },
    },
  ];

  return {
    version: 8,
    glyphs: "/vendor/glyphs/{fontstack}/{range}.pbf",
    sources: {
      online: {
        type: "raster",
        tiles: ["https://tile.openstreetmap.org/{z}/{x}/{y}.png"],
        tileSize: 256,
        maxzoom: 19,
        attribution: "© OpenStreetMap contributors",
      },
      region: {
        // 多区域并集：后端按 bbox 路由（低档持久 + 会话临时高档 + legacy 单档）。
        // 未覆盖处返回 204（MapLibre 当空层）→ 出框不再整片报错。
        type: "vector",
        tiles: ["/api/tiles/{z}/{x}/{y}"],
        minzoom: 0,
        maxzoom: 16,
        attribution: "© OpenStreetMap contributors",
      },
      dem3d: {
        // DEM：后端惰性代理 + 有界 LRU 缓存（在线看哪儿取哪儿，看过自动离线）。
        // 2D 山影(hillshade) 与 3D 地形(setTerrain) 共用此源；raw terrarium（放大交给运行期）。
        // ~90m（z≤11，省流量）；缩小到 z<8 时前端守卫会关掉 3D，避免拉全省/全国。
        type: "raster-dem",
        tiles: ["/api/dem/{z}/{x}/{y}"],
        tileSize: 256,
        encoding: "terrarium",
        minzoom: 8,
        maxzoom: 11,
        attribution: "AWS Terrain Tiles",
      },
    },
    layers,
  };
}

// POI 分级配色（OSM Carto 图标各有一色；此处按 class 给圆点上色近似）
const POI_COLOR = [
  "match", ["get", "class"],
  "hospital", "#da0092",
  "railway", "#0066ff",
  "bus", "#0066ff",
  "park", "#00b000",
  "attraction", "#734a08",
  "harbor", "#0077c0",
  "college", "#734a08",
  "school", "#734a08",
  "stadium", "#00b000",
  "zoo", "#00b000",
  "town_hall", "#734a08",
  "cemetery", "#00b000",
  "library", "#734a08",
  "police", "#0066ff",
  "post", "#734a08",
  "grocery", "#734a08",
  "fast_food", "#a06800",
  "clothing_store", "#734a08",
  "cafe", "#a06800",
  "restaurant", "#a06800",
  "fuel", "#734a08",
  "atm", "#734a08",
  "lodging", "#0092da",
  "#734a08",
];

// setLocalBase 用于切换"本地矢量底图 ↔ 在线 OSM 栅格"的图层 id 清单。
const LOCAL_VECTOR_LAYERS = [
  "osm-landcover", "osm-landuse", "osm-park", "osm-water", "osm-waterway",
  "osm-building", "osm-building-outline", "osm-boundary",
  ...ROADS.map((r) => `osm-road-${r[0]}-casing`),
  ...ROADS.map((r) => `osm-road-${r[0]}`),
  "osm-road-nobike",
  "osm-rail", "osm-path-cycleway", "osm-path",
  "osm-poi-label",
  "osm-place", "osm-road-label", "osm-water-label",
];

export { makeBaseStyle, LOCAL_VECTOR_LAYERS, POI_COLOR };