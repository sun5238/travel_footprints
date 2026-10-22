// 路书编辑器纯函数测试（node --test，零依赖）。
// 数据契约来自后端 store 序列化器；fixture 形态与其对齐。
import { test } from "node:test";
import assert from "node:assert/strict";

import {
  bboxOfLine,
  boundsOverlapUnion,
  boundsWithinUnion,
  coveredMaxzoom,
  cumulativeKm,
  DEFAULT_CITY,
  defaultLastCity,
  emptyEditorState,
  editorReducer,
  gridCellsOf,
  haversineKm,
  keepCandidateIdx,
  loopCenterBaseVisible,
  loopPlanGate,
  matchPlaceName,
  modeLabel,
  normalizePoints,
  orderLandmarksAlongRoute,
  parseLastCity,
  pointsToPayload,
  renderElevSvg,
  shouldRefreshPointName,
  suggestRoutebookName,
  thumbSvgHtml,
  filterRoutebooks,
  sliceLineByKm,
  smoothPathD,
  splitCandidatesByCommon,
  starsToHtml,
  stopLabel,
  tilesCovered,
} from "../../frontend/logic_routebook.js";

const PTS = [
  { id: 1, name: "成都", lat: 30.65, lng: 104.06, pos_kind: "exact", stop_type: null, stop_name: "", stop_note: "" },
  { id: 2, name: "映秀", lat: 31.05, lng: 103.56, pos_kind: "exact", stop_type: "charging", stop_name: "映秀充电站", stop_note: "国网" },
  { id: 3, name: "无坐标点", lat: null, lng: null, pos_kind: "none", stop_type: null, stop_name: "", stop_note: "" },
];

test("modeLabel 中文化", () => {
  assert.equal(modeLabel("cycling"), "骑行");
  assert.equal(modeLabel("void"), "void");
});

test("stopLabel 映射停靠类型", () => {
  assert.equal(stopLabel({ stop_type: "charging" }), "充电");
  assert.equal(stopLabel({ stop_type: null }), null);
});

test("normalizePoints snake→camel 且标记有/无坐标", () => {
  const pts = normalizePoints(PTS);
  assert.equal(pts.length, 3);
  assert.equal(pts[0].posKind, "exact");
  assert.equal(pts[0].hasCoords, true);
  assert.equal(pts[2].hasCoords, false);
  assert.equal(pts[1].stopType, "charging");
});

test("pointsToPayload camel→snake 且不带前端 id", () => {
  const editor = normalizePoints(PTS);
  const payload = pointsToPayload(editor);
  assert.equal(payload[1].stop_type, "charging");
  assert.equal(payload[0].pos_kind, "exact");
  assert.equal("id" in payload[0], false);
});

test("editorReducer load 填充状态并还原几何来源", () => {
  const state = editorReducer(emptyEditorState(), {
    type: "load",
    book: {
      id: 7, name: "骑行", mode: "cycling",
      mileage_km: 9.0, mileage_manual: false,
      geometry: { source: "engine", geojson: { type: "LineString", coordinates: [[100, 30], [101, 30]] } },
      points: PTS, stops: [],
    },
  });
  assert.equal(state.id, 7);
  assert.equal(state.mode, "cycling");
  assert.equal(state.mileageKm, 9.0);
  assert.equal(state.line.type, "LineString");
  assert.equal(state.source, "engine");
  assert.equal(state.overrideGeo, null);
});

test("editorReducer 手工覆盖线：drawVertex→applyOverride→clearOverride", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "drawVertex", lng: 100, lat: 30 });
  s = editorReducer(s, { type: "drawVertex", lng: 101, lat: 30.5 });
  assert.equal(s.source, "override");
  assert.deepEqual(s.overrideGeo.coordinates, [[100, 30], [101, 30.5]]);
  s = editorReducer(s, { type: "applyOverride" });
  assert.equal(s.line.type, "LineString");
  assert.equal(s.source, "override");
  s = editorReducer(s, { type: "clearOverride" });
  assert.equal(s.line, null);
  assert.equal(s.source, "engine");
});

test("editorReducer 途经点增删移动（纯函数，不改原状态）", () => {
  const s0 = editorReducer(emptyEditorState(), { type: "load", book: { points: PTS } });
  const before = s0.points[0].lng;
  const s1 = editorReducer(s0, { type: "movePoint", id: 1, lat: 31, lng: 110 });
  assert.equal(s1.points[0].lng, 110);
  assert.equal(s0.points[0].lng, before); // 原状态未被改
  const s2 = editorReducer(s1, { type: "removePoint", id: 2 });
  assert.equal(s2.points.length, 2);
  assert.ok(s2.points.every((p) => p.id !== 2));
  const s3 = editorReducer(s2, { type: "addPoint", id: 99, lat: 33, lng: 108 });
  assert.equal(s3.points.length, 3);
  // s2 起点为 id=1（exact），末点为 id=3（无坐标）。
  // 新点智能分流插到"终点前"（index 1），原末位 id=3 仍为末位 → points[2] 仍无坐标。
  assert.equal(s3.points[1].id, 99);
  assert.equal(s3.points[1].posKind, "exact");
  assert.equal(s3.points[2].id, 3);
});

test("editorReducer 途经点改名", () => {
  const s0 = editorReducer(emptyEditorState(), { type: "load", book: { points: PTS } });
  const s1 = editorReducer(s0, { type: "renamePoint", id: 1, name: "成都市区" });
  assert.equal(s1.points[0].name, "成都市区");
  // 未知 id 不动
  const s2 = editorReducer(s1, { type: "renamePoint", id: 999, name: "x" });
  assert.equal(s2.points[1].name, "映秀");
});

test("editorReducer addPoint 地图点击智能分流起点→终点→途经", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  assert.equal(s.points.length, 1);
  assert.equal(s.points[0].lat, 30); // 第 1 点 → 起点
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  assert.equal(s.points.length, 2);
  assert.equal(s.points[1].lat, 31); // 第 2 点 → 终点
  // 第 3 点 → 插到终点前作途经，不替换终点
  s = editorReducer(s, { type: "addPoint", id: 3, lat: 30.5, lng: 103.5 });
  assert.equal(s.points.length, 3);
  assert.equal(s.points[0].lat, 30); // 起点不变
  assert.equal(s.points[2].lat, 31); // 终点不变
  assert.equal(s.points[1].lat, 30.5); // 新点落在中间
  // 第 4 点仍插在终点前
  s = editorReducer(s, { type: "addPoint", id: 4, lat: 30.7, lng: 103.7 });
  assert.equal(s.points.length, 4);
  assert.equal(s.points[3].lat, 31); // 终点仍为 31
  assert.equal(s.points[2].lat, 0.7 + 30); // 最新途经点
});

test("editorReducer undoLastPoint 撤销最近加点", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  s = editorReducer(s, { type: "addPoint", id: 3, lat: 30.5, lng: 103.5 });
  assert.equal(s.points.length, 3);
  const before = s.points.slice(0, 2);
  s = editorReducer(s, { type: "undoLastPoint" });
  assert.equal(s.points.length, 2);
  assert.deepEqual(s.points, before); // 仅移除末位，前面顺序与 id 不变
  // 空状态撤销是 no-op
  let e = emptyEditorState();
  e = editorReducer(e, { type: "undoLastPoint" });
  assert.equal(e.points.length, 0);
});

test("editorReducer clearEndpoint / setEndpoint 起点终点固定栏", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  s = editorReducer(s, { type: "addPoint", id: 3, lat: 30.5, lng: 103.5 });
  // 起点 / 终点改名（不动途经）
  s = editorReducer(s, { type: "setEndpoint", which: "start", name: "成都" });
  s = editorReducer(s, { type: "setEndpoint", which: "end", name: "映秀" });
  assert.equal(s.points[0].name, "成都");
  assert.equal(s.points[2].name, "映秀");
  assert.equal(s.points[1].name, "途经点 1"); // 途经点自动命名（地图选点不空白）
  // 清空起点 → 第二点升为起点
  s = editorReducer(s, { type: "clearEndpoint", which: "start" });
  assert.equal(s.points.length, 2);
  assert.equal(s.points[0].name, "途经点 1"); // 原途经点升为起点，自动名保留
  assert.equal(s.points[1].name, "映秀");
  // 清空终点 → 移除末位
  s = editorReducer(s, { type: "clearEndpoint", which: "end" });
  assert.equal(s.points.length, 1);
  // 空状态 clearEndpoint 是 no-op
  let e = emptyEditorState();
  e = editorReducer(e, { type: "clearEndpoint", which: "start" });
  assert.equal(e.points.length, 0);
});

test("editorReducer addPoint 显式 role 覆盖智能分流", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  s = editorReducer(s, { type: "addPoint", id: 9, lat: 29, lng: 105, role: "start" });
  assert.equal(s.points[0].lat, 29);
  assert.equal(s.points[1].lat, 30);
  s = editorReducer(s, { type: "addPoint", id: 10, lat: 32, lng: 102, role: "end" });
  assert.equal(s.points[s.points.length - 1].lat, 32);
});

test("editorReducer addPoint role=waypoint + null 坐标作占位行", () => {
  // 手动"+ 添加途经点"按钮：lat/lng=null 占位，待用户填坐标
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  s = editorReducer(s, { type: "addPoint", id: 99, lat: null, lng: null, role: "waypoint" });
  assert.equal(s.points.length, 3);
  assert.equal(s.points[1].id, 99); // 落在终点前
  assert.equal(s.points[1].hasCoords, false);
  assert.equal(s.points[1].posKind, "none");
  assert.equal(s.points[2].id, 2); // 终点仍保留
});

test("editorReducer addPoint 地图选点途经自动命名（名称不空白）", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });            // 起点（无名，有标签）
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });            // 终点（无名）
  assert.equal(s.points[0].name, "");
  assert.equal(s.points[1].name, "");
  // 第 3 点地图点选 → 途经，自动名"途经点 1"
  s = editorReducer(s, { type: "addPoint", id: 3, lat: 30.5, lng: 103.7 });
  assert.equal(s.points[1].name, "途经点 1");
  assert.equal(s.points[1].lat, 30.5);
  // 第 4 点途经 → "途经点 2"
  s = editorReducer(s, { type: "addPoint", id: 4, lat: 30.6, lng: 103.8 });
  assert.equal(s.points[2].name, "途经点 2");
  // 显式 role=waypoint 同样自动命名
  let s2 = editorReducer(emptyEditorState(), { type: "addPoint", id: 1, role: "start", lat: null, lng: null });
  s2 = editorReducer(s2, { type: "addPoint", id: 2, role: "end", lat: null, lng: null });
  s2 = editorReducer(s2, { type: "addPoint", id: 9, role: "waypoint", lat: null, lng: null });
  assert.equal(s2.points[1].name, "途经点 1");
  // 显式传 name 不覆盖
  let s3 = editorReducer(emptyEditorState(), { type: "addPoint", id: 1, role: "start", lat: null, lng: null });
  s3 = editorReducer(s3, { type: "addPoint", id: 2, role: "end", lat: null, lng: null });
  s3 = editorReducer(s3, { type: "addPoint", id: 9, role: "waypoint", name: "我的点", lat: null, lng: null });
  assert.equal(s3.points[1].name, "我的点");
});

test("editorReducer setEndpointCoord 手动起终点坐标（单字段更新、空串归 null）", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  // 改起点 lat 单字段
  s = editorReducer(s, { type: "setEndpointCoord", which: "start", lat: "30.5678" });
  assert.equal(s.points[0].lat, 30.5678);
  assert.equal(s.points[0].lng, 104); // 未传的字段保留
  assert.equal(s.points[0].hasCoords, true);
  // 终点 lng 单字段（2 点时终点是 points[1]）
  s = editorReducer(s, { type: "setEndpointCoord", which: "end", lng: "103.5" });
  assert.equal(s.points[1].lng, 103.5);
  assert.equal(s.points[1].lat, 31);
  // 起点两字段都清空 → hasCoords=false，posKind=none
  s = editorReducer(s, { type: "setEndpointCoord", which: "start", lat: "" });
  s = editorReducer(s, { type: "setEndpointCoord", which: "start", lng: "" });
  assert.equal(s.points[0].lat, null);
  assert.equal(s.points[0].hasCoords, false);
  assert.equal(s.points[0].posKind, "none");
  // 非法值（NaN）不应当 hasCoords=true、保持 lat/lng=NaN 落入；setEndpointCoord 不得把NaN 当合法
  s = editorReducer(s, { type: "setEndpointCoord", which: "start", lat: "abc" });
  assert.equal(s.points[0].hasCoords, false);
});

test("editorReducer setWaypointCoord 途经点手动坐标", () => {
  // 起点+途经占位+终点
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  s = editorReducer(s, { type: "addPoint", id: 9, lat: null, lng: null, role: "waypoint" });
  assert.equal(s.points[1].hasCoords, false);
  // 给途经点填坐标
  s = editorReducer(s, { type: "setWaypointCoord", id: 9, lat: "30.5", lng: "103.7" });
  assert.equal(s.points[1].lat, 30.5);
  assert.equal(s.points[1].lng, 103.7);
  assert.equal(s.points[1].hasCoords, true);
  assert.equal(s.points[1].posKind, "exact");
  // 未知 id 不动
  const before = s.points[1].lat;
  const after = editorReducer(s, { type: "setWaypointCoord", id: 99999, lat: "1" });
  assert.equal(after.points[1].lat, before);
});

test("editorReducer load 后 addPoint 第一/第二点仍走智能分流", () => {
  // load 时空数组 → 加点重走 0 点起、1 点终流程（无遗留状态干扰）
  let s = editorReducer(emptyEditorState(), { type: "load", book: { points: [] } });
  assert.equal(s.points.length, 0);
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30, lng: 104 });
  assert.equal(s.points[0].lat, 30);
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 31, lng: 103 });
  assert.equal(s.points[1].lat, 31);
});

test("editorReducer setEndpointCoord 空状态下 no-op（不动 points）", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "setEndpointCoord", which: "start", lat: "30" });
  assert.equal(s.points.length, 0);
  s = editorReducer(s, { type: "setEndpointCoord", which: "end", lng: "104" });
  assert.equal(s.points.length, 0);
});

test("editorReducer load 以服务端为准（后端重算已保手动值）", () => {
  const s = editorReducer(emptyEditorState(), { type: "setManualMileage", km: 88.5 });
  assert.equal(s.mileageKm, 88.5);
  assert.equal(s.mileageManual, true);
  const reloaded = editorReducer(s, { type: "load", book: { mileage_km: 9.0, mileage_manual: false } });
  assert.equal(reloaded.mileageKm, 9.0);
  assert.equal(reloaded.mileageManual, false);
});

// ---------- 城市作用域地名匹配 ----------
const PLACES_CD = [
  { id: 1, name: "广都", lat: 30.5, lng: 104.0, kind: "landmark", cityId: 1 }, // 成都下的广都
  { id: 2, name: "宽窄巷子", lat: 30.67, lng: 104.05, kind: "scene", cityId: 1 },
  { id: 3, name: "广都桥", lat: 30.5, lng: 104.1, kind: "landmark", cityId: 1 },
  { id: 4, name: "南桥", lat: 31.0, lng: 103.6, kind: "landmark", cityId: 2 }, // 都江堰下
];
const CITIES = [
  { id: 1, name: "成都", lat: 30.67, lng: 104.06 },
  { id: 2, name: "都江堰", lat: 31.0, lng: 103.6 },
];

test("matchPlaceName 单匹配直接填坐标（当前城市作用域）", () => {
  const r = matchPlaceName("宽窄巷子", PLACES_CD, CITIES);
  assert.equal(r.matched.id, 2);
  assert.equal(r.matched.lat, 30.67);
  assert.equal(r.candidates.length, 0);
});

test("matchPlaceName 多匹配回候选且 matched=null", () => {
  // "广都" 子串命中"广都"+"广都桥"两条
  const r = matchPlaceName("广都", PLACES_CD, CITIES);
  assert.equal(r.matched, null);
  assert.equal(r.candidates.length, 2);
  assert.ok(r.candidates.some((c) => c.name === "广都"));
  assert.ok(r.candidates.some((c) => c.name === "广都桥"));
});

test("matchPlaceName 城市名本身作端点（用城市中心坐标）", () => {
  const r = matchPlaceName("成都", PLACES_CD, CITIES);
  assert.equal(r.matched.source, "city");
  assert.equal(r.matched.lat, 30.67);
  assert.equal(r.matched.lng, 104.06);
});

test("matchPlaceName 跨城前缀写法：成都广都 → 解析城市+地点，回 cityId 联动", () => {
  // "成都 广都" → 在成都下找"广都"，仍多匹配（广都/广都桥），但 cityId=1 让 UI 切城
  const r = matchPlaceName("成都 广都", PLACES_CD, CITIES);
  assert.equal(r.cityId, 1);
  assert.equal(r.matched, null);
  assert.ok(r.candidates.length >= 1);

  // "成都 宽窄巷子" → 单匹配
  const r2 = matchPlaceName("成都 宽窄巷子", PLACES_CD, CITIES);
  assert.equal(r2.matched.id, 2);
  assert.equal(r2.cityId, 1);
});

test("matchPlaceName 无空格连写：都江堰南桥 → 解析城市+地点", () => {
  // "都江堰南桥" 无空格 → 最长城市名前缀"都江堰"+"南桥"
  const r = matchPlaceName("都江堰南桥", PLACES_CD, CITIES);
  assert.equal(r.cityId, 2);
  assert.equal(r.matched.id, 4); // 南桥
  assert.equal(r.matched.lat, 31.0);
  assert.equal(r.matched.lng, 103.6);
  // "成都宽窄巷子" 无空格连写也能单匹配
  const r2 = matchPlaceName("成都宽窄巷子", PLACES_CD, CITIES);
  assert.equal(r2.cityId, 1);
  assert.equal(r2.matched.id, 2);
  // "成都广都" 无空格连写 → 仍多匹配
  const r3 = matchPlaceName("成都广都", PLACES_CD, CITIES);
  assert.equal(r3.cityId, 1);
  assert.equal(r3.matched, null);
  assert.ok(r3.candidates.length >= 1);
});

test("matchPlaceName 最长城市前缀防歧义", () => {
  // 设两个城市名前缀重叠：成都 / 成都某某（如双流区）— 取最长
  const cities = [
    { id: 1, name: "成都", lat: 30.67, lng: 104.06 },
    { id: 2, name: "成华区", lat: 30.7, lng: 104.1 }, // 与"成都"开头重叠
  ];
  const places = [
    { id: 10, name: "春熙路", lat: 30.65, lng: 104.08, kind: "scene", cityId: 1 },
    { id: 11, name: "某某地", lat: 30.7, lng: 104.1, kind: "scene", cityId: 2 },
  ];
  // "成都春熙路" 应取"成都"+"春熙路"
  const r = matchPlaceName("成都春熙路", places, cities);
  assert.equal(r.cityId, 1);
  assert.equal(r.matched.id, 10);
});

test("matchPlaceName 城市前缀写法但地点不存在 → 零匹配且不限流回本城", () => {
  // 当前 rbPlaces 是 成都 下的 PLACES_CD，输入"都江堰不存在"切到都江堰，但都江堰池里也找不到
  // 注：scopeCityId=2 若 rbPlaces 不含 cityId=2 的项 → scope=空 → 零匹配
  const r = matchPlaceName("都江堰不存在", PLACES_CD, CITIES);
  assert.equal(r.cityId, 2);
  assert.equal(r.matched, null);
  assert.equal(r.candidates.length, 0);
});

test("matchPlaceName 零匹配返回空候选（UI 提示地图选点）", () => {
  const r = matchPlaceName("不存在的地方", PLACES_CD, CITIES);
  assert.equal(r.matched, null);
  assert.equal(r.candidates.length, 0);
});

test("editorReducer setPointName 单匹配 → 填坐标清候选", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: null, lng: null });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  // 起点（idx=0）输入"宽窄巷子"
  s = editorReducer(s, { type: "setPointName", idx: 0, name: "宽窄巷子" });
  assert.equal(s.points[0].name, "宽窄巷子");
  assert.equal(s.points[0].lat, 30.67);
  assert.equal(s.points[0].lng, 104.05);
  assert.equal(s.points[0].hasCoords, true);
  assert.equal(s.points[0].posKind, "exact");
  assert.equal(s.points[0].candidates.length, 0);
});

test("editorReducer setPointName 多匹配 → 留候选不动坐标", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: null, lng: null });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  s = editorReducer(s, { type: "setPointName", idx: 0, name: "广都" });
  assert.equal(s.points[0].lat, null); // 未填坐标
  assert.equal(s.points[0].hasCoords, false);
  assert.equal(s.points[0].candidates.length, 2);
});

test("editorReducer setPointName 零匹配 → 清坐标但留名（强制地图选点提示）", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30.5, lng: 104.0 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  // 起点原有坐标，输入"不存在"失焦 → 应清掉坐标（避免无效）
  s = editorReducer(s, { type: "setPointName", idx: 0, name: "不存在" });
  assert.equal(s.points[0].name, "不存在");
  assert.equal(s.points[0].lat, null);
  assert.equal(s.points[0].hasCoords, false);
});

test("editorReducer pickCandidate → 填用户选的地点坐标并清候选", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: null, lng: null });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  s = editorReducer(s, { type: "setPointName", idx: 0, name: "广都" });
  // 候选含 广都 和 广都桥，用户点选"广都桥"
  const cand = s.points[0].candidates.find((c) => c.name === "广都桥");
  s = editorReducer(s, { type: "pickCandidate", idx: 0, candidate: cand });
  assert.equal(s.points[0].name, "广都桥");
  assert.equal(s.points[0].lat, 30.5);
  assert.equal(s.points[0].lng, 104.1);
  assert.equal(s.points[0].candidates.length, 0);
});

test("editorReducer setPointName 城市名作端点 pos_kind=city", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: null, lng: null });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  s = editorReducer(s, { type: "setPointName", idx: 0, name: "成都" });
  assert.equal(s.points[0].lat, 30.67);
  assert.equal(s.points[0].posKind, "city");
  assert.equal(s._pendingCityId, null); // 城市名本身不切城
});

test("editorReducer load 保留城市作用域（重算/保存回 load 不丢地点池）", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = { ...s, cityId: 1 };
  const reloaded = editorReducer(s, { type: "load", book: { id: 9, points: [] } });
  assert.equal(reloaded.cityId, 1);
  assert.equal(reloaded.rbPlaces.length, PLACES_CD.length);
});

test("editorReducer setEditorCity 清旧候选（跨城旧候选失效）", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: null, lng: null });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  s = editorReducer(s, { type: "setPointName", idx: 0, name: "广都" });
  assert.equal(s.points[0].candidates.length, 2);
  s = editorReducer(s, { type: "setEditorCity", cityId: 2, rbPlaces: [], rbCities: CITIES });
  assert.equal(s.cityId, 2);
  assert.equal(s.points[0].candidates.length, 0); // 旧候选被清
});

test("editorReducer setCandidates 注入在线候选（不清坐标）", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: null, lng: null });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  // 本地零匹配后注入在线候选
  s = editorReducer(s, { type: "setCandidates", idx: 0, candidates: [
    { id: "online-1", name: "南桥", lat: 31.0, lng: 103.6, kind: null, source: "online", display: "南桥, 都江堰" },
  ] });
  assert.equal(s.points[0].candidates.length, 1);
  assert.equal(s.points[0].candidates[0].source, "online");
  assert.equal(s.points[0].candidates[0].display, "南桥, 都江堰");
});

test("editorReducer reorderWaypoint 途经拖拽换序（不动起点/终点）", () => {
  let s = emptyEditorState();
  s = editorReducer(s, { type: "addPoint", id: 1, role: "start", lat: 30, lng: 104 });
  s = editorReducer(s, { type: "addPoint", id: 2, role: "end", lat: 31, lng: 103 });
  s = editorReducer(s, { type: "addPoint", id: 5, role: "waypoint", lat: 30.5, lng: 103.6 }); // 途经1
  s = editorReducer(s, { type: "addPoint", id: 6, role: "waypoint", lat: 30.6, lng: 103.7 }); // 途经2
  assert.deepEqual(s.points.map((p) => p.id), [1, 5, 6, 2]);
  // 拖 途经1(id5) 到 途经2 位（points index 2）
  s = editorReducer(s, { type: "reorderWaypoint", id: 5, toIndex: 2 });
  assert.deepEqual(s.points.map((p) => p.id), [1, 6, 5, 2]);
  // 反向常见排序：把 6 移回末途经位(index 2)
  s = editorReducer(s, { type: "reorderWaypoint", id: 6, toIndex: 2 });
  assert.deepEqual(s.points.map((p) => p.id), [1, 5, 6, 2]);
  // 尝试移动起点/终点 → 不应动
  const before = s.points.map((p) => p.id);
  s = editorReducer(s, { type: "reorderWaypoint", id: 1, toIndex: 2 });
  s = editorReducer(s, { type: "reorderWaypoint", id: 2, toIndex: 1 });
  assert.deepEqual(s.points.map((p) => p.id), before);
  // clamp：toIndex 越界收敛到途经区间
  s = editorReducer(s, { type: "reorderWaypoint", id: 6, toIndex: 99 });
  assert.deepEqual(s.points.map((p) => p.id), [1, 5, 6, 2]); // 已在末途经位，clamp 到 2 无变化
});

test("editorReducer pickCandidate 接受在线候选填坐标", () => {
  let s = editorReducer(emptyEditorState(), {
    type: "setRbPlaces", rbPlaces: PLACES_CD, rbCities: CITIES,
  });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: null, lng: null });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: null, lng: null });
  s = editorReducer(s, { type: "setCandidates", idx: 0, candidates: [
    { id: "online-1", name: "南桥", lat: 31.0, lng: 103.6, kind: null, source: "online" },
  ] });
  s = editorReducer(s, { type: "pickCandidate", idx: 0, candidate: s.points[0].candidates[0] });
  assert.equal(s.points[0].name, "南桥");
  assert.equal(s.points[0].lat, 31.0);
  assert.equal(s.points[0].lng, 103.6);
  assert.equal(s.points[0].posKind, "exact"); // online 来源按 exact 处理
  assert.equal(s.points[0].candidates.length, 0);
});

// ---------- 备选路线（routeCandidates / pickRouteCandidate） ----------

const CAND_LINES = [
  { line: { type: "LineString", coordinates: [[100.0, 30.0], [100.015, 30.0], [100.03, 30.0]] }, distanceKm: 2.5 },
  { line: { type: "LineString", coordinates: [[100.0, 30.0], [100.01, 30.0], [100.02, 30.0], [100.03, 30.0]] }, distanceKm: 9.0 },
];

test("editorReducer setRouteCandidates 注入候选（重置高亮）", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CAND_LINES });
  assert.equal(s.routeCandidates.length, 2);
  assert.equal(s.routeCandidates[1].distanceKm, 9.0);
  assert.equal(s.selectedCandidateIdx, null); // 重选时重置
});

test("editorReducer pickRouteCandidate 设置高亮、不动 line", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CAND_LINES });
  const lineBefore = s.line;
  s = editorReducer(s, { type: "pickRouteCandidate", idx: 1 });
  assert.equal(s.selectedCandidateIdx, 1);
  // 换线由 app.js 在 PATCH 成功回调 load 完成，reducer 不直接改 line（P1-4）
  assert.equal(s.line, lineBefore);
});

test("editorReducer pickRouteCandidate 越界/空候选 no-op", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CAND_LINES });
  const before = s.selectedCandidateIdx;
  s = editorReducer(s, { type: "pickRouteCandidate", idx: 99 });
  assert.equal(s.selectedCandidateIdx, before);
  s = editorReducer(s, { type: "pickRouteCandidate", idx: -1 });
  assert.equal(s.selectedCandidateIdx, before);
  const empty = editorReducer(emptyEditorState(), { type: "pickRouteCandidate", idx: 0 });
  assert.equal(empty.routeCandidates.length, 0);
});

test("editorReducer 非白名单动作清空候选（movePoint 后旧候选失效）", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CAND_LINES });
  s = editorReducer(s, { type: "pickRouteCandidate", idx: 1 });
  assert.equal(s.selectedCandidateIdx, 1);
  // 拖动途经点（点/线变化）→ 候选立即失效
  s = editorReducer(s, { type: "movePoint", id: 1, lat: 30.1, lng: 100.1 });
  assert.equal(s.routeCandidates.length, 0);
  assert.equal(s.selectedCandidateIdx, null);
  // 白名单动作（如 setError / autoName）不清空
  s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CAND_LINES });
  s = editorReducer(s, { type: "setError", error: "x" });
  assert.equal(s.routeCandidates.length, 2);
  s = editorReducer(s, { type: "autoName", name: "x" });
  assert.equal(s.routeCandidates.length, 2, "autoName 是派生值动作，绝不能清候选");
});

test("editorReducer clearRouteCandidates 清空", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CAND_LINES });
  s = editorReducer(s, { type: "pickRouteCandidate", idx: 1 });
  s = editorReducer(s, { type: "clearRouteCandidates" });
  assert.equal(s.routeCandidates.length, 0);
  assert.equal(s.selectedCandidateIdx, null);
});

// ---------- 草稿 → 提交保存（draftNew / setPlannedLine / adoptRouteCandidate / saved） ----------

test("editorReducer draftNew 新建=本地草稿（不进库、锁定 mode、置 dirty）", () => {
  const s = editorReducer(emptyEditorState(), { type: "draftNew", name: "国庆骑行", mode: "cycling" });
  assert.equal(s.id, null);
  assert.equal(s.name, "国庆骑行");
  assert.equal(s.mode, "cycling");
  assert.equal(s.line, null);
  assert.equal(s.dirty, true);
});

test("editorReducer setPlannedLine 落本地 line+里程+engine（不落库）", () => {
  const line = { type: "LineString", coordinates: [[100.0, 30.0], [100.015, 30.0], [100.03, 30.0]] };
  const s = editorReducer(emptyEditorState(), { type: "setPlannedLine", line, distanceKm: 2.5 });
  assert.equal(s.line, line);
  assert.equal(s.source, "engine");
  assert.equal(s.mileageKm, 2.5);
  assert.equal(s.mileageManual, false);
  assert.equal(s.dirty, true);
});

test("editorReducer adoptRouteCandidate 本地换线（不 PATCH）、清候选、置 dirty", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CAND_LINES });
  s = editorReducer(s, { type: "adoptRouteCandidate", idx: 1 });
  assert.equal(s.line, CAND_LINES[1].line);
  assert.equal(s.mileageKm, 9.0);
  assert.equal(s.routeCandidates.length, 0);
  assert.equal(s.selectedCandidateIdx, null);
  assert.equal(s.source, "engine");
  assert.equal(s.dirty, true);
  // 越界 no-op
  const lineBefore = s.line;
  s = editorReducer(s, { type: "adoptRouteCandidate", idx: 99 });
  assert.equal(s.line, lineBefore);
});

test("editorReducer saved 清 dirty", () => {
  let s = editorReducer(emptyEditorState(), { type: "draftNew", name: "x", mode: "driving" });
  assert.equal(s.dirty, true);
  s = editorReducer(s, { type: "saved" });
  assert.equal(s.dirty, false);
});

// ---------- 环线模式（loopMode） ----------

test("editorReducer setLoopMode 开关 + 置 dirty", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopMode", on: true });
  assert.equal(s.loopMode, true);
  assert.equal(s.dirty, true);
  s = editorReducer(s, { type: "setLoopMode", on: false });
  assert.equal(s.loopMode, false);
});

test("editorReducer 环线模式下 addPoint 追加到末位（无终点槽）", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopMode", on: true });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30.0, lng: 100.0, role: "start" });
  assert.equal(s.points.length, 1);
  // 第 2 个点：普通模式会当"终点"，环线模式应作为途经追加到末位
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 30.0, lng: 100.01 });
  assert.equal(s.points.length, 2);
  assert.equal(s.points[0].id, 1); // 锚点在首位
  assert.equal(s.points[1].id, 2);
});

test("editorReducer load 读显式 loop 字段（不按几何闭合反推）", () => {
  const closed = { type: "LineString", coordinates: [[100.0, 30.0], [100.01, 30.0], [100.0, 30.0]] };
  // 几何闭合但 loop=false → 普通线（钉死"不再反推"）
  const notLoop = editorReducer(emptyEditorState(), { type: "load", book: { points: [], loop: false, geometry: { source: "engine", geojson: closed } } });
  assert.equal(notLoop.loopMode, false);
  // 显式 loop=true → 环线
  const loop = editorReducer(emptyEditorState(), { type: "load", book: { points: [], loop: true, geometry: { source: "engine", geojson: closed } } });
  assert.equal(loop.loopMode, true);
});

test("editorReducer load 恢复 loop_center（后端字段）", () => {
  const b = editorReducer(emptyEditorState(), { type: "load", book: { points: [], loop: true, loop_center: { name: "黑龙滩", lat: 30.035, lng: 104.125 } } });
  assert.equal(b.loopCenter.name, "黑龙滩");
  assert.equal(b.loopCenter.hasCoords, true);
  assert.deepEqual([b.loopCenter.lat, b.loopCenter.lng], [30.035, 104.125]);
  // 缺坐标 / null → null
  assert.equal(editorReducer(emptyEditorState(), { type: "load", book: { points: [], loop_center: { name: "x" } } }).loopCenter, null);
  assert.equal(editorReducer(emptyEditorState(), { type: "load", book: { points: [], loop_center: null } }).loopCenter, null);
});

// ---------- 环绕中心（loopCenter） ----------

test("editorReducer setLoopCenter 置坐标 + dirty；clearLoopCenter 清空", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopMode", on: true });
  s = editorReducer(s, { type: "setLoopCenter", lat: 30.035, lng: 104.125 });
  assert.deepEqual([s.loopCenter.lat, s.loopCenter.lng], [30.035, 104.125]);
  assert.equal(s.loopCenter.hasCoords, true);
  assert.equal(s.dirty, true);
  s = editorReducer(s, { type: "clearLoopCenter" });
  assert.equal(s.loopCenter, null);
});

test("editorReducer renameLoopCenter 回填地名；无中心则不动", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopCenter", lat: 30.0, lng: 104.0 });
  s = editorReducer(s, { type: "renameLoopCenter", name: "黑龙滩" });
  assert.equal(s.loopCenter.name, "黑龙滩");
  const s2 = editorReducer(emptyEditorState(), { type: "renameLoopCenter", name: "x" });
  assert.equal(s2.loopCenter, null); // 无中心 → 原状
});

test("editorReducer load 无 loop_center 则清空；draftNew 归零", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopCenter", lat: 30.0, lng: 104.0 });
  // 载入一本无 loop_center 的书 → 覆盖为 null（不再保留旧本地中心）
  s = editorReducer(s, { type: "load", book: { points: [], geometry: { source: "engine", geojson: null } } });
  assert.equal(s.loopCenter, null);
  let d = editorReducer(emptyEditorState(), { type: "setLoopCenter", lat: 30.0, lng: 104.0 });
  d = editorReducer(d, { type: "draftNew", name: "x", mode: "driving" });
  assert.equal(d.loopCenter, null);
});

// ---------- 环线规划触发门槛（loopPlanGate） ----------

test("loopPlanGate 无起点 → no-anchor", () => {
  const s = { ...emptyEditorState(), loopMode: true };
  assert.deepEqual(loopPlanGate(s), { ok: false, reason: "no-anchor" });
});

test("loopPlanGate 无坐标点不算起点（仍 no-anchor）", () => {
  const s = { ...emptyEditorState(), loopMode: true, points: [{ id: 1, lat: null, lng: null }] };
  assert.deepEqual(loopPlanGate(s), { ok: false, reason: "no-anchor" });
});

test("loopPlanGate 有起点但无途经点、无环绕中心 → no-center", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopMode", on: true });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30.0, lng: 100.0, role: "start" });
  assert.deepEqual(loopPlanGate(s), { ok: false, reason: "no-center" });
});

test("loopPlanGate 起点 + 环绕中心 → ok", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopMode", on: true });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30.0, lng: 100.0, role: "start" });
  s = editorReducer(s, { type: "setLoopCenter", lat: 30.02, lng: 100.02 });
  assert.deepEqual(loopPlanGate(s), { ok: true });
});

test("loopPlanGate 起点 + 途经点（无环绕中心）→ ok（手动闭合链放行）", () => {
  let s = editorReducer(emptyEditorState(), { type: "setLoopMode", on: true });
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30.0, lng: 100.0, role: "start" });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 30.01, lng: 100.01 });
  assert.deepEqual(loopPlanGate(s), { ok: true });
});

// ---------- 海拔剖面 / 爬坡单元几何工具 ----------

test("haversineKm 纬度 1° 约 111km", () => {
  const d = haversineKm(30, 100, 31, 100);
  assert.ok(Math.abs(d - 111.19) < 0.5, `got ${d}`);
});

test("shouldRefreshPointName 换点改名 / 微调保留 / 无坐标不判", () => {
  const anchor = { lat: 30.5, lng: 104.06 }; // 广都
  // 远距离重选（黑龙滩 ~50km）→ 应刷新地名
  assert.equal(shouldRefreshPointName(anchor, 30.05, 104.15), true);
  // 原地微调（<1km）→ 保留原输入名
  assert.equal(shouldRefreshPointName(anchor, 30.501, 104.061), false);
  // 空占位行 / 缺坐标 → 不判（走新建命名）
  assert.equal(shouldRefreshPointName({ lat: null, lng: null }, 30.05, 104.15), false);
  assert.equal(shouldRefreshPointName(null, 30.05, 104.15), false);
});

test("cumulativeKm 首项为 0 且单调递增", () => {
  const cum = cumulativeKm([[100, 30], [100, 30.01], [100, 30.02]]);
  assert.equal(cum.length, 3);
  assert.equal(cum[0], 0);
  assert.ok(cum[1] > 0 && cum[2] > cum[1]);
});

test("sliceLineByKm 切出子段含插值端点", () => {
  const coords = [[100, 30], [100.01, 30], [100.02, 30]]; // ~1.93km
  const seg = sliceLineByKm(coords, 0, 1.0);
  assert.ok(seg.length >= 2);
  assert.ok(Math.abs(seg[0][0] - 100) < 1e-6);
  const last = seg[seg.length - 1][0];
  assert.ok(last > 100 && last < 100.02);
  // 坐标不足 → 空
  assert.deepEqual(sliceLineByKm([[100, 30]], 0, 1), []);
});

test("smoothPathD 生成 n-1 段三次贝塞尔", () => {
  const pts = [[0, 0], [10, 20], [20, 30], [30, 25]];
  const d = smoothPathD(pts);
  assert.ok(d.startsWith("M 0 0"));
  assert.equal((d.match(/ C /g) || []).length, pts.length - 1);
});

test("smoothPathD 单调不过冲（y 落在值域内）", () => {
  const d = smoothPathD([[0, 10], [10, 20], [20, 30]]);
  const ys = [...d.matchAll(/[\d.]+ ([\d.]+)/g)].map((m) => parseFloat(m[1]));
  assert.ok(Math.min(...ys) >= 10 - 1e-6 && Math.max(...ys) <= 30 + 1e-6);
});

// ---------- 自动备选：选中候选 + 共用/差异切分 ----------

const CANDS = [
  { line: { type: "LineString", coordinates: [[100, 30], [100.01, 30]] }, distanceKm: 2.5 },
  { line: { type: "LineString", coordinates: [[100, 30], [100.05, 30]] }, distanceKm: 9.0 },
];

test("selectRouteCandidate 换当前线但保留候选（可反复切）", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CANDS });
  assert.equal(s.routeCandidates.length, 2);
  s = editorReducer(s, { type: "selectRouteCandidate", idx: 1 });
  assert.equal(s.selectedCandidateIdx, 1);
  assert.deepEqual(s.line, CANDS[1].line); // 当前线 = 选中的候选
  assert.equal(s.mileageKm, 9.0);
  assert.equal(s.routeCandidates.length, 2); // 候选保留
  s = editorReducer(s, { type: "selectRouteCandidate", idx: 0 });
  assert.equal(s.selectedCandidateIdx, 0);
  assert.deepEqual(s.line, CANDS[0].line);
});

test("selectRouteCandidate 越界/空候选是 no-op", () => {
  const empty = editorReducer(emptyEditorState(), { type: "selectRouteCandidate", idx: 0 });
  assert.equal(empty.selectedCandidateIdx, null);
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CANDS });
  const before = s.line;
  s = editorReducer(s, { type: "selectRouteCandidate", idx: 99 });
  assert.equal(s.selectedCandidateIdx, null);
  assert.equal(s.line, before);
});

test("selectRouteCandidate auto:true 不置 dirty；用户选才置", () => {
  let s = editorReducer(emptyEditorState(), { type: "setRouteCandidates", candidates: CANDS });
  assert.equal(s.dirty, false);
  s = editorReducer(s, { type: "selectRouteCandidate", idx: 0, auto: true });
  assert.equal(s.dirty, false); // 自动规划默认选中：不算用户改动
  assert.deepEqual(s.line, CANDS[0].line);
  s = editorReducer(s, { type: "selectRouteCandidate", idx: 1 });
  assert.equal(s.dirty, true); // 用户点候选 = 改动
});

test("setError 不改变 dirty（保留用户改动）", () => {
  let s = editorReducer(emptyEditorState(), { type: "setName", name: "x" });
  assert.equal(s.dirty, true);
  s = editorReducer(s, { type: "setError", error: "出错了" });
  assert.equal(s.dirty, true); // 此前 setError 会误清 dirty
  assert.equal(s.error, "出错了");
});

test("setEditorCity auto:true 不置 dirty；默认置", () => {
  const clean = emptyEditorState();
  const auto = editorReducer(clean, { type: "setEditorCity", auto: true, cityId: null, rbPlaces: [], rbCities: [] });
  assert.equal(auto.dirty, false);
  const manual = editorReducer(clean, { type: "setEditorCity", cityId: null, rbPlaces: [], rbCities: [] });
  assert.equal(manual.dirty, true);
});

test("loopCenterBaseVisible：草稿/改动显示，查看已存隐藏", () => {
  assert.equal(loopCenterBaseVisible({ loopMode: true, id: null, dirty: false }), true); // 新草稿
  assert.equal(loopCenterBaseVisible({ loopMode: true, id: 5, dirty: false }), false); // 查看已存
  assert.equal(loopCenterBaseVisible({ loopMode: true, id: 5, dirty: true }), true); // 改过
  assert.equal(loopCenterBaseVisible({ loopMode: false, id: null, dirty: true }), false); // 非环线
});

test("keepCandidateIdx 保留用户在等待期手选的候选", () => {
  // 用户在"规划中"期间点了备选 #2（索引 1）→ 结果落地后仍选它，不能顶回 #0
  assert.equal(keepCandidateIdx(1, 3), 1);
  assert.equal(keepCandidateIdx(2, 3), 2);
  // 首次规划（还没选过）→ 默认首条
  assert.equal(keepCandidateIdx(null, 3), 0);
  assert.equal(keepCandidateIdx(undefined, 3), 0);
  // 新候选变少，旧索引越界 → 回默认首条
  assert.equal(keepCandidateIdx(2, 2), 0);
  // 空/非法输入不炸
  assert.equal(keepCandidateIdx(1, 0), 0);
  assert.equal(keepCandidateIdx(1, null), 0);
  assert.equal(keepCandidateIdx(-1, 3), 0);
});

test("splitCandidatesByCommon 共用段实心/独有段区分", () => {
  const A = { type: "LineString", coordinates: [[100, 30], [100.01, 30], [100.02, 30], [100.03, 30]] };
  const B = { type: "LineString", coordinates: [[100, 30], [100.01, 30], [100.05, 30], [100.06, 30]] };
  const [ra, rb] = splitCandidatesByCommon([A, B]);
  assert.equal(ra[0].shared, true); // 前两点两条线共用
  assert.equal(ra[ra.length - 1].shared, false);
  assert.equal(rb[0].shared, true);
  assert.equal(rb[rb.length - 1].shared, false);
  // 相邻片段共享端点，不断线
  assert.deepEqual(ra[1].coords[0], ra[0].coords[ra[0].coords.length - 1]);
});

test("splitCandidatesByCommon 完全相同/单条 → 全共用", () => {
  const L = { type: "LineString", coordinates: [[100, 30], [100.01, 30]] };
  const [r] = splitCandidatesByCommon([L, { type: "LineString", coordinates: [[100, 30], [100.01, 30]] }]);
  assert.ok(r.every((x) => x.shared));
  const [single] = splitCandidatesByCommon([L]);
  assert.ok(single.every((x) => x.shared));
});

// ---- 底图覆盖：0.5° 网格 + 并集相交/包含（与后端 tilebuild 同语义）----

test("gridCellsOf 与后端 tilebuild.cells_of_bbox 同键同序", () => {
  assert.deepEqual(gridCellsOf({ south: 30.0, west: 103.5, north: 30.5, east: 104.0 }), [
    "30.0_103.5", "30.0_104.0", "30.5_103.5", "30.5_104.0",
  ]);
  // 数组口径 [s,w,n,e]
  assert.deepEqual(gridCellsOf([30.0, 103.5, 30.5, 104.0]), [
    "30.0_103.5", "30.0_104.0", "30.5_103.5", "30.5_104.0",
  ]);
  // 跨格 + 负坐标
  assert.deepEqual(gridCellsOf([-0.1, -0.1, 0.1, 0.1]), ["-0.5_-0.5", "-0.5_0.0", "0.0_-0.5", "0.0_0.0"]);
  assert.deepEqual(gridCellsOf(null), []);
});

test("gridCellsOf 支持 MapLibre LngLatBounds 形状", () => {
  const fake = { getSouth: () => 30.0, getWest: () => 103.5, getNorth: () => 30.5, getEast: () => 104.0 };
  assert.deepEqual(gridCellsOf(fake), ["30.0_103.5", "30.0_104.0", "30.5_103.5", "30.5_104.0"]);
});

test("boundsOverlapUnion 相交判定", () => {
  const union = [30.0, 103.5, 31.0, 104.5];
  assert.equal(boundsOverlapUnion({ south: 30.2, west: 103.6, north: 30.8, east: 104.2 }, union), true);
  assert.equal(boundsOverlapUnion({ south: 30.0, west: 103.5, north: 31.0, east: 104.5 }, union), true);
  assert.equal(boundsOverlapUnion({ south: 40.0, west: 103.6, north: 41.0, east: 104.2 }, union), false);
  assert.equal(boundsOverlapUnion({ south: 30.2, west: 200.0, north: 30.8, east: 201.0 }, union), false);
  assert.equal(boundsOverlapUnion(null, union), false);
  assert.equal(boundsOverlapUnion({ south: 30.2, west: 103.6, north: 30.8, east: 104.2 }, null), false);
});

test("boundsWithinUnion 完全包含判定", () => {
  const union = [30.0, 103.5, 31.0, 104.5];
  assert.equal(boundsWithinUnion({ south: 30.2, west: 103.6, north: 30.8, east: 104.2 }, union), true);
  assert.equal(boundsWithinUnion({ south: 29.9, west: 103.6, north: 30.8, east: 104.2 }, union), false); // 南越界
  assert.equal(boundsWithinUnion({ south: 30.2, west: 103.6, north: 30.8, east: 104.9 }, union), false); // 东越界
});

// 线坐标 → bbox [s,w,n,e]（DEM 预取用）；顺序与点序无关，点为 [lng,lat]。
test("bboxOfLine 求 bbox 且顺序固定 south,west,north,east", () => {
  const line = [[103.56, 31.05], [104.06, 30.65], [103.9, 30.9]];
  assert.deepEqual(bboxOfLine(line), [30.65, 103.56, 31.05, 104.06]);
});

test("bboxOfLine 点不足/非法 → null", () => {
  assert.equal(bboxOfLine([]), null);
  assert.equal(bboxOfLine([[104, 30]]), null);
  assert.equal(bboxOfLine(null), null);
  assert.equal(bboxOfLine([[NaN, 30], ["x", 31]]), null); // 全部非法
});

// ---- zoom 感知覆盖判定（tilesCovered / coveredMaxzoom）----

const COV = {
  bounds: [30.0, 103.5, 31.0, 104.5],
  regions: [
    { bbox: [30.1, 103.4, 31.4, 104.8], maxzoom: 14 }, // legacy
    { bbox: [30.0, 104.0, 30.5, 104.5], maxzoom: 16 }, // 一个 0.5° 高档格
  ],
};

test("coveredMaxzoom 取相交 region 的最大 maxzoom；不相交 → -1", () => {
  assert.equal(coveredMaxzoom(COV.regions, [30.6, 104.1, 30.7, 104.2]), 14);
  assert.equal(coveredMaxzoom(COV.regions, [30.2, 104.1, 30.3, 104.2]), 16); // 落在高档格
  assert.equal(coveredMaxzoom(COV.regions, [10.0, 10.0, 10.1, 10.1]), -1);
  assert.equal(coveredMaxzoom([], COV.bounds), -1);
  assert.equal(coveredMaxzoom(null, COV.bounds), -1);
});

test("tilesCovered：框内且 zoom ≤ 已切档 → 覆盖；超档/出框 → 不覆盖", () => {
  // 框内、z14 → 已切到 14，覆盖
  assert.equal(tilesCovered({ south: 30.6, west: 104.1, north: 30.7, east: 104.2 }, 14, COV), true);
  // 框内、z15 但只切到 14 → 不覆盖（需补切）
  assert.equal(tilesCovered({ south: 30.6, west: 104.1, north: 30.7, east: 104.2 }, 15, COV), false);
  // 高档格内 z16 → 覆盖
  assert.equal(tilesCovered({ south: 30.2, west: 104.1, north: 30.3, east: 104.2 }, 16, COV), true);
  // 出框（黑龙滩下方 s<30）→ 不覆盖
  assert.equal(tilesCovered({ south: 29.9, west: 104.0, north: 30.0, east: 104.2 }, 12, COV), false);
  assert.equal(tilesCovered({ south: 30.6, west: 104.1, north: 30.7, east: 104.2 }, 12, null), false);
});

// ---- 记住上次选中的城市（仅编辑器，不记镜头）----

test("defaultLastCity 为首都北京", () => {
  assert.deepEqual(defaultLastCity(), { name: "北京", lng: 116.4, lat: 39.9 });
  assert.equal(DEFAULT_CITY, "北京");
});

test("parseLastCity 容错：合法解析 / 缺失损坏非法 → null", () => {
  assert.deepEqual(parseLastCity('{"name":"成都","lng":104.06,"lat":30.67}'), { name: "成都", lng: 104.06, lat: 30.67 });
  assert.deepEqual(parseLastCity({ name: " 北京 ", lng: 116.4, lat: 39.9 }), { name: "北京", lng: 116.4, lat: 39.9 });
  assert.equal(parseLastCity(null), null);
  assert.equal(parseLastCity(""), null);
  assert.equal(parseLastCity("{bad json"), null);
  assert.equal(parseLastCity('{"name":"成都","lng":104.06}'), null); // 缺 lat
  assert.equal(parseLastCity('{"lng":104,"lat":30}'), null); // 缺 name
  assert.equal(parseLastCity('{"name":" ","lng":104,"lat":30}'), null); // 空名
});

// ---- 质量评分星级 ----
test("starsToHtml: 满/空星串，越高越推荐", () => {
  assert.equal(starsToHtml(5), "★★★★★");
  assert.equal(starsToHtml(3), "★★★☆☆");
  assert.equal(starsToHtml(1), "★☆☆☆☆");
});
test("starsToHtml: 越界夹到 0..5，非法输入为空", () => {
  assert.equal(starsToHtml(0), "☆☆☆☆☆");
  assert.equal(starsToHtml(9), "★★★★★");
  assert.equal(starsToHtml(null), "");
  assert.equal(starsToHtml("x"), "");
});

// ---- 沿途关键点排序（orderLandmarksAlongRoute） ----
test("orderLandmarksAlongRoute：按沿线里程重排为起点→终点", () => {
  // 折线：西(104.0) → 东(104.1)；点按乱序给，应按经度（=沿线距离）升序重排
  const coords = [[104.0, 30.0], [104.05, 30.0], [104.1, 30.0]];
  const kps = [
    { name: "东", lat: 30.0, lng: 104.1 },
    { name: "西", lat: 30.0, lng: 104.0 },
    { name: "中", lat: 30.0, lng: 104.05 },
  ];
  assert.deepEqual(orderLandmarksAlongRoute(coords, kps).map((k) => k.name), ["西", "中", "东"]);
});

test("orderLandmarksAlongRoute：无坐标的点排末尾且保持原序", () => {
  const coords = [[104.1, 30.0], [104.0, 30.0]];
  const kps = [
    { name: "无A", lat: null, lng: null },
    { name: "起点侧", lat: 30.0, lng: 104.0 },
    { name: "无B", lat: 30.0, lng: NaN },
  ];
  assert.deepEqual(
    orderLandmarksAlongRoute(coords, kps).map((k) => k.name),
    ["起点侧", "无A", "无B"]
  );
});

test("orderLandmarksAlongRoute：坐标不足/单点 → 原样返回", () => {
  const kps = [{ name: "a", lat: 30, lng: 104 }, { name: "b", lat: 30.1, lng: 104.1 }];
  assert.equal(orderLandmarksAlongRoute([], kps), kps);
  assert.equal(orderLandmarksAlongRoute([[104, 30]], kps), kps);
});

// ---- 路线缩略图（thumbSvgHtml） ----
test("thumbSvgHtml：坐标不足/退化单点 → 空串", () => {
  assert.equal(thumbSvgHtml([]), "");
  assert.equal(thumbSvgHtml([[104, 30]]), "");
  assert.equal(thumbSvgHtml([[104, 30], [104, 30]]), ""); // 两点重合，画不出线
});

test("thumbSvgHtml：北向上（lat 大的点 y 小）+ 起终点标记", () => {
  const svg = thumbSvgHtml([[104.0, 30.0], [104.0, 31.0]]);
  assert.ok(svg.startsWith("<svg"));
  const m = svg.match(/<polyline points="([^"]+)"/);
  assert.ok(m, "有 polyline");
  const pts = m[1].split(" ").map((s) => s.split(",").map(Number));
  assert.equal(pts.length, 2);
  assert.ok(pts[0][1] > pts[1][1], "北点（lat=31）应在上（y 更小）");
  assert.ok(svg.includes('fill="#16a34a"'), "起点绿圆");
  assert.ok(svg.includes('fill="#dc2626"'), "终点红方");
});

test("thumbSvgHtml：闭合环线首尾相接且无终点标记", () => {
  const ring = [[104.0, 30.0], [104.1, 30.0], [104.1, 30.1], [104.0, 30.0]];
  // 故意不给闭合尾点，closed 应把首点接回
  const open = ring.slice(0, 3);
  const svg = thumbSvgHtml(open, { closed: true });
  const m = svg.match(/<polyline points="([^"]+)"/);
  const pts = m[1].split(" ").map((s) => s.split(",").map(Number));
  assert.deepEqual(pts[0], pts[pts.length - 1], "首点接回尾点成环");
  assert.ok(!svg.includes("#dc2626"), "环线不画终点标");
  assert.ok(svg.includes('fill="#16a34a"'), "仍画起点标");
});

test("thumbSvgHtml：大几何抽稀到 maxPts 以内", () => {
  const coords = [];
  for (let i = 0; i < 2000; i++) coords.push([104 + i * 0.0001, 30 + i * 0.00001]);
  const svg = thumbSvgHtml(coords, { maxPts: 100 });
  const m = svg.match(/<polyline points="([^"]+)"/);
  const n = m[1].split(" ").length;
  assert.ok(n <= 102, `抽稀后 ${n} 点应 ≤ ~102（maxPts+首尾）`);
});

// ---- 自动命名（suggestRoutebookName） ----
test("suggestRoutebookName：起终点 + 模式组合", () => {
  const mk = (...names) => names.map((n, i) => ({ id: i + 1, name: n }));
  assert.equal(
    suggestRoutebookName({ mode: "cycling", points: mk("成都", "都江堰") }),
    "成都 → 都江堰 · 骑行"
  );
  assert.equal(
    suggestRoutebookName({ mode: "driving", points: mk("成都", "都江堰") }),
    "成都 → 都江堰 · 自驾"
  );
});

test("suggestRoutebookName：环线用锚点名 + 途经数", () => {
  const mk = (...names) => names.map((n, i) => ({ id: i + 1, name: n }));
  assert.equal(
    suggestRoutebookName({ mode: "cycling", loopMode: true, points: mk("黑龙滩") }),
    "黑龙滩 环线 · 骑行"
  );
  assert.equal(
    suggestRoutebookName({ mode: "cycling", loopMode: true, points: mk("黑龙滩", "A", "B") }),
    "黑龙滩 环线 · 骑行（2 途经）"
  );
  assert.equal(
    suggestRoutebookName({ mode: "driving", points: mk("成都", "映秀", "都江堰") }),
    "成都 → 都江堰 · 自驾（1 途经）"
  );
});

test("suggestRoutebookName：往返/无名字/单点普通线", () => {
  const mk = (...names) => names.map((n, i) => ({ id: i + 1, name: n }));
  assert.equal(
    suggestRoutebookName({ mode: "walking", points: mk("青城山", "青城山") }),
    "青城山 往返 · 徒步"
  );
  assert.equal(suggestRoutebookName({ mode: "cycling", points: mk("", "") }), "");
  assert.equal(suggestRoutebookName({ mode: "cycling", points: mk("孤点") }), ""); // 普通线单点不成对
});

// ---- 列表组合过滤（filterRoutebooks） ----
const FBOOKS = [
  { id: 1, mode: "cycling", mileage_km: 12 },
  { id: 2, mode: "cycling", mileage_km: 59 },
  { id: 3, mode: "driving", mileage_km: 220 },
  { id: 4, mode: "walking", mileage_km: null },
];

test("filterRoutebooks：模式 + 距离区间组合", () => {
  assert.deepEqual(
    filterRoutebooks(FBOOKS, { mode: "cycling" }).map((b) => b.id),
    [1, 2]
  );
  assert.deepEqual(
    filterRoutebooks(FBOOKS, { mode: "cycling", distMin: 20, distMax: 100 }).map((b) => b.id),
    [2]
  );
  assert.deepEqual(
    filterRoutebooks(FBOOKS, { distMin: 50 }).map((b) => b.id),
    [2, 3]
  );
  assert.deepEqual(
    filterRoutebooks(FBOOKS, { distMax: 13 }).map((b) => b.id),
    [1]
  );
});

test("filterRoutebooks：无里程的书在有距离界时排除；空串=无界", () => {
  assert.deepEqual(
    filterRoutebooks(FBOOKS, { distMin: "" }).map((b) => b.id),
    [1, 2, 3, 4]
  );
  assert.deepEqual(
    filterRoutebooks(FBOOKS, { distMin: "0", distMax: "" }).map((b) => b.id),
    [1, 2, 3] // id=4 无里程被排除
  );
  assert.deepEqual(filterRoutebooks(FBOOKS, {}).map((b) => b.id), [1, 2, 3, 4]);
});

// ---- 海拔剖面渲染（renderElevSvg） ----
test("renderElevSvg：无 profile → null；海拔缺失 → 空图 + 提示文案", () => {
  assert.equal(renderElevSvg(null), null);
  assert.equal(renderElevSvg({}), null);
  const noEle = renderElevSvg({ profile: [{ d_km: 0, ele: null }], total_km: 5 });
  assert.equal(noEle.svg, "");
  assert.ok(noEle.text.includes("海拔未取得"));
});

test("renderElevSvg：正常剖面出 svg + 汇总文案；highlightIdx 改色带透明度", () => {
  const p = {
    profile: [{ d_km: 0, ele: 500 }, { d_km: 5, ele: 900 }],
    climbs: [{ d0_km: 0, d1_km: 3, len_km: 3, asc_m: 400, avg_grade_pct: 13, max_grade_pct: 15, level: "较难" }],
    total_km: 5, ascent_m: 400, avg_slope_pct: 8, max_slope_pct: 15, difficulty: "较难",
  };
  const r = renderElevSvg(p);
  assert.ok(r.svg.startsWith("<svg"));
  assert.ok(r.text.includes("全程 5 km"));
  assert.ok(r.text.includes("爬升 400 m"));
  assert.ok(r.svg.includes("rgba(225,29,72,0.06)"), "未高亮爬坡带淡色");
  const hl = renderElevSvg(p, { highlightIdx: 0 });
  assert.ok(hl.svg.includes("rgba(225,29,72,0.18)"), "高亮爬坡带加深");
});

// ---- 自动命名状态机（nameManual / autoName） ----
test("autoName 仅在非人工态改名且不置 dirty；setName 空名解除人工", () => {
  let s = editorReducer(emptyEditorState(), { type: "draftNew", name: "", mode: "cycling" });
  assert.equal(s.nameManual, false);
  s = editorReducer(s, {
    type: "autoName",
    name: suggestRoutebookName(s),
  });
  // 无点时建议名为空，autoName 保持旧名
  assert.equal(s.name, "");
  // 地图点两下 + 起/终点命名（真实链路），watch 派发 autoName
  s = editorReducer(s, { type: "addPoint", id: 1, lat: 30.65, lng: 104.06 });
  s = editorReducer(s, { type: "addPoint", id: 2, lat: 30.99, lng: 103.62 });
  s = editorReducer(s, { type: "setEndpoint", which: "start", name: "成都" });
  s = editorReducer(s, { type: "setEndpoint", which: "end", name: "都江堰" });
  s = editorReducer(s, { type: "autoName", name: suggestRoutebookName(s) });
  assert.equal(s.name, "成都 → 都江堰 · 骑行");
  assert.equal(s.dirty, true, "draftNew 已置 dirty，autoName 不清净也不加重（保持原值）");
  // 用户改名 → 人工态，autoName 不再覆盖
  s = editorReducer(s, { type: "setName", name: "周末骑都江堰" });
  assert.equal(s.nameManual, true);
  s = editorReducer(s, { type: "autoName", name: "别的名字" });
  assert.equal(s.name, "周末骑都江堰");
  // 清空 → 解除人工，autoName 恢复
  s = editorReducer(s, { type: "setName", name: "" });
  assert.equal(s.nameManual, false);
  s = editorReducer(s, { type: "autoName", name: suggestRoutebookName(s) });
  assert.equal(s.name, "成都 → 都江堰 · 骑行");
});

test("draftNew 带名 / load 已存名 均视为人工命名", () => {
  let s = editorReducer(emptyEditorState(), { type: "draftNew", name: "我的路书", mode: "driving" });
  assert.equal(s.nameManual, true);
  s = editorReducer(s, { type: "autoName", name: "x" });
  assert.equal(s.name, "我的路书");
  const loaded = editorReducer(emptyEditorState(), {
    type: "load",
    book: { id: 1, name: "旧书名", mode: "driving", geometry: { source: "engine", geojson: null }, points: [], stops: [] },
  });
  assert.equal(loaded.nameManual, true);
  const loadedEmpty = editorReducer(emptyEditorState(), {
    type: "load",
    book: { id: 2, name: "", mode: "driving", geometry: { source: "engine", geojson: null }, points: [], stops: [] },
  });
  assert.equal(loadedEmpty.nameManual, false);
});
