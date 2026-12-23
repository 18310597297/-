// 罗盘取数 worker —— 直接调「商品卡列表」数据接口，按商品ID拉结构化数据。
// 并发：在同一个 ego 浏览器里开 CONCURRENCY 个页面，Promise 池并行 fetch。
// 参数（globalThis.__ARGS_FILE__）：
//   {
//     "productIds": ["...", ...],      // 空=整店
//     "beginDate": "YYYY-MM-DD",
//     "endDate":   "YYYY-MM-DD",
//     "outDir": "<abs 目录>",
//     "outJson": "<abs>",
//     "concurrency": 3                 // 页面数（默认 3）
//   }
const fs = await import("node:fs/promises");

const argPath = globalThis.__ARGS_FILE__;
if (!argPath) { console.error("ARG_MISSING"); process.exit(64); }
const cfg = JSON.parse(await fs.readFile(argPath, "utf8"));
const PRODUCT_IDS = cfg.productIds || [];
const BEGIN_DATE = cfg.beginDate;
const END_DATE = cfg.endDate;
const OUT_DIR = cfg.outDir;
const OUT_JSON = cfg.outJson;
const CONCURRENCY = Math.max(1, Math.min(6, parseInt(cfg.concurrency || "3", 10)));
if (!BEGIN_DATE || !END_DATE || !OUT_DIR || !OUT_JSON) { console.error("ARG_INVALID"); process.exit(64); }

const LIST_PAGE = "https://compass.jinritemai.com/shop/merchandise-traffic";
const API = "/compass_api/shop/product_card/channel_product/channel_product_card_list";

function d2c(s) { const [y, m, d] = s.split("-"); return `${y}/${m}/${d} 00:00:00`; }
const BEGIN = d2c(BEGIN_DATE);
const END = d2c(END_DATE);

function decodeValue(v) {
  if (v == null) return null;
  if (v.value_str != null) return v.value_str;
  const unit = v.unit, raw = v.value;
  if (unit === 3) return raw / 100;
  if (unit === 4) return raw;
  return raw;
}

function extractRow(row) {
  const ci = row.cell_info || {};
  const out = { metrics: {}, ratios: {}, extra: {} };
  for (const [, group] of Object.entries(ci)) {
    if (!group || typeof group !== "object") continue;
    for (const [k, cell] of Object.entries(group)) {
      if (!cell || typeof cell !== "object") continue;
      const iv = cell.index_values;
      if (iv && (iv.value || iv.out_period_ratio)) {
        const name = k.replace(/_index_values$/, "");
        out.metrics[name] = decodeValue(iv.value);
        if (iv.out_period_ratio) out.ratios[name] = decodeValue(iv.out_period_ratio);
        continue;
      }
      if (cell.value && typeof cell.value === "object") out.extra[k] = decodeValue(cell.value);
    }
  }
  const prod = ci.product || {};
  out.product_id = prod.product_id_value ? prod.product_id_value.value.value_str : "";
  out.product_name = prod.product_name_value ? prod.product_name_value.value.value_str : "";
  out.price = prod.product_price_value ? decodeValue(prod.product_price_value.value) : null;
  out.detail_url = prod.product_detail_h5_url_value ? prod.product_detail_h5_url_value.value.value_str : "";
  return out;
}

function buildUrl(searchWord, pageNo, pageSize) {
  const qs = new URLSearchParams({
    date_type: "21", end_date: END, begin_date: BEGIN, activity_id: "", is_activity: "false",
    category_code: "", product_status: "0", search_word: searchWord || "", is_asc: "false",
    channel: "all", product_tab: "0", only_abnormal: "false",
    page_no: String(pageNo), page_size: String(pageSize),
  });
  return API + "?" + qs.toString();
}

const task = await taskSpace(`罗盘取数 ${PRODUCT_IDS.length || "整店"}件`);
// 主页面用于登录检查
const mainPage = task.page("p1");
await mainPage.goto(LIST_PAGE, { timeout: 60000 });
await mainPage.waitForTimeout(4000);
const loginOk = await mainPage.evaluate(() => {
  const t = document.body.innerText;
  return t.includes("商品卡列表") && !/扫码登录|请登录|验证码/.test(t.slice(0, 400));
});
if (!loginOk) {
  console.error("NOT_LOGGED_IN: 罗盘未登录或已过期");
  await task.handOff();
  process.exit(2);
}

// 建并发页面池（复用 mainPage + 额外页面）
const pages = [mainPage];
for (let i = 1; i < CONCURRENCY; i++) {
  const pg = await task.newPage();
  await pg.goto(LIST_PAGE, { timeout: 60000 });
  await pg.waitForTimeout(2500);
  pages.push(pg);
}

await fs.mkdir(OUT_DIR, { recursive: true });

async function fetchOn(page, searchWord, pageNo, pageSize) {
  const r = await page.fetch(buildUrl(searchWord, pageNo, pageSize), { timeout: 30000 });
  const j = JSON.parse(r.body);
  if (j.st !== 0) throw new Error("接口 st=" + j.st + " msg=" + (j.msg || ""));
  return { rows: j.data || [], total: (j.page_result && j.page_result.total) || 0 };
}

const results = [];

if (PRODUCT_IDS.length === 0) {
  // 整店：逐页拉（单页亦可，这里分页稳妥）
  const rec = { product_id: "*", status: "running" };
  try {
    const pageSize = 100;
    let pageNo = 1, all = [], total = null;
    do {
      const { rows, total: t } = await fetchOn(pages[0], "", pageNo, pageSize);
      total = t; all = all.concat(rows);
      if (all.length >= total) break;
      pageNo++;
    } while (pageNo <= 50);
    const items = all.map(extractRow);
    const p = `${OUT_DIR}/商品卡数据_整店.json`;
    await fs.writeFile(p, JSON.stringify({ scope: "shop", total, count: items.length, items }, null, 2), "utf8");
    rec.status = "done"; rec.file = p; rec.size = (await fs.stat(p)).size; rec.message = `整店 ${items.length} 件`;
  } catch (e) { rec.status = "failed"; rec.message = String(e).slice(0, 200); }
  results.push(rec);
} else {
  // 并发池：每个商品一次 fetch，分配到页面
  let idx = 0;
  async function worker(page) {
    while (true) {
      const my = idx++;
      if (my >= PRODUCT_IDS.length) break;
      const pid = PRODUCT_IDS[my];
      const rec = { product_id: pid, status: "pending", file: "", size: 0, message: "" };
      try {
        const { rows, total } = await fetchOn(page, pid, 1, 10);
        if (total === 0 || rows.length === 0) {
          rec.status = "no_data"; rec.message = "该店铺无此商品（跨店铺不可见）";
        } else {
          const item = extractRow(rows[0]);
          const payload = { product_id: pid, begin_date: BEGIN_DATE, end_date: END_DATE, item };
          const p = `${OUT_DIR}/商品卡数据_${pid}.json`;
          await fs.writeFile(p, JSON.stringify(payload, null, 2), "utf8");
          rec.status = "done"; rec.file = p; rec.size = (await fs.stat(p)).size;
          rec.message = `pay_cnt=${item.metrics.pay_cnt ?? "-"} pay_amt=${item.metrics.pay_amt ?? "-"}`;
        }
      } catch (e) {
        rec.status = "failed"; rec.message = String(e).slice(0, 200);
      }
      results.push(rec);
    }
  }
  await Promise.all(pages.map((pg) => worker(pg)));
  // 保持输出顺序与输入一致
  const order = new Map(PRODUCT_IDS.map((p, i) => [p, i]));
  results.sort((a, b) => (order.get(a.product_id) ?? 0) - (order.get(b.product_id) ?? 0));
}

const summary = {
  ok: results.every((r) => r.status === "done" || r.status === "no_data"),
  done: results.filter((r) => r.status === "done").length,
  no_data: results.filter((r) => r.status === "no_data").length,
  failed: results.filter((r) => r.status === "failed").length,
  concurrency: pages.length,
  results,
};
await fs.writeFile(OUT_JSON, JSON.stringify(summary, null, 2), "utf8");
console.log("RESULT:" + JSON.stringify({ ok: summary.ok, done: summary.done, no_data: summary.no_data, failed: summary.failed, concurrency: pages.length, outJson: OUT_JSON }));
await task.finish({ keep: [] });
