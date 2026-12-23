// 千川取数 worker —— 由 Python 后端通过 `ego-browser nodejs` 调用。
// 输入（环境无关，全部从 argv 读取，因为 ego 脚本不继承 shell env）：
//   argv[2] = 参数 JSON 的绝对文件路径，形如：
//     { "ebpid": "...", "date": "YYYY-MM-DD", "outJson": "<abs path>" }
// 输出：把结果 JSON 写到 outJson，并在 stdout 打印一行前缀 RESULT: 的摘要，便于后端解析。
//
// 说明：ego 脚本运行在新的 Node 进程中，process.argv 可用；不依赖 shell 环境变量。

const fs = await import("node:fs/promises");

const argPath = globalThis.__ARGS_FILE__;
if (!argPath) {
  console.error("ARG_MISSING: globalThis.__ARGS_FILE__ 未设置");
  process.exit(64);
}
const cfg = JSON.parse(await fs.readFile(argPath, "utf8"));

const EBPID = String(cfg.ebpid || "");
const DATE = String(cfg.date || "");          // YYYY-MM-DD
const OUT_JSON = String(cfg.outJson || "");
const ACCOUNT_TYPE = 80;
const PAGE_LIMIT = 100;
const MAX_PAGES = 200;

if (!EBPID || !DATE || !OUT_JSON) {
  console.error("ARG_INVALID: ebpid/date/outJson 必填");
  process.exit(64);
}

// 计算 [date 00:00, date+1 00:00) 的本地时间戳（秒）
const [y, m, d] = DATE.split("-").map(Number);
const start = new Date(y, m - 1, d);
const end = new Date(y, m - 1, d + 1);
const startTime = String(Math.floor(start.getTime() / 1000));
const endTime = String(Math.floor(end.getTime() / 1000));

const WORKBENCH_URL = `https://business.oceanengine.com/ebp/account-manage/ecp/bidding/universe/uni?ebpid=${EBPID}`;

const BASE_BODY = {
  startTime,
  endTime,
  cascadeMetrics: ["ad_name", "ad_id"],
  fields: ["stat_cost_for_roi2", "total_pay_order_count_for_roi2", "total_pay_order_gmv_for_roi2"],
  orderField: "total_pay_order_count_for_roi2",
  orderType: 1,
  accountType: ACCOUNT_TYPE,
  filter: { pricingCategory: [2], campaign: { marketingGoal: ["1"] }, ad: {} },
  refer: "ebp,7460465270428139529,7471055054527823910,ebp_promotion_ecp_roi2_product_ad",
};

const task = await taskSpace(`千川取数 ${DATE}`);
const page = task.page("p1");

await page.goto(WORKBENCH_URL, { timeout: 60_000 });
await page.waitForTimeout(3000);

// 1. 登录检查
let user = null;
try {
  const r = await page.fetch("/api/ebp/ebp_info/get_global_info", { timeout: 30_000 });
  const j = JSON.parse(r.body);
  if (j && j.code === 0 && j.data && j.data.coreUser) user = j.data.coreUser;
} catch (e) {
  // handled below
}
if (!user) {
  console.error("NOT_LOGGED_IN: 千川工作台未登录或已过期");
  await task.handOff();
  process.exit(2);
}

// 2. 分页拉取
async function fetchPage(pageNo, limit) {
  const r = await page.fetch(`/api/ebp/promotion/ecp/get_roi2_ad_list?ebpid=${EBPID}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ ...BASE_BODY, offset: pageNo, limit }),
    timeout: 60_000,
  });
  const j = JSON.parse(r.body);
  if (j.code !== 0) throw new Error(`接口 code=${j.code} msg=${j.msg || ""}`);
  return (j.data && j.data.list) || [];
}

const details = [];
let pageNo = 1;
let stopFlag = false;
while (!stopFlag && pageNo <= MAX_PAGES) {
  const list = await fetchPage(pageNo, PAGE_LIMIT);
  for (const it of list) {
    const orders = parseInt((it.metrics && it.metrics.total_pay_order_count_for_roi2) || "0", 10);
    if (orders <= 0) { stopFlag = true; break; }
    details.push({
      product_id: it.ad_goods_first_id || "",
      product_name: it.ad_goods_first_name || "",
      account: it.roi2_anchor_name || "",
      advertiser_id: it.advertiser_id || "",
      ad_id: it.ad_id || "",
      ad_name: it.ad_name || "",
      orders,
      cost: parseFloat((it.metrics && it.metrics.stat_cost_for_roi2) || "0") || 0,
      gmv: parseFloat((it.metrics && it.metrics.total_pay_order_gmv_for_roi2) || "0") || 0,
      goods_len: parseInt(it.ad_goods_lenth || "1", 10) || 1,
    });
  }
  if (list.length < PAGE_LIMIT) stopFlag = true;
  pageNo++;
}

details.sort((a, b) => b.orders - a.orders || b.cost - a.cost);

// 3. 聚合
const byProduct = new Map();
for (const d2 of details) {
  const key = d2.product_id || `(无商品ID)-${d2.ad_id}`;
  if (!byProduct.has(key)) {
    byProduct.set(key, { product_id: d2.product_id, product_name: d2.product_name, accounts: new Set(), advertiser_ids: new Set(), orders: 0, cost: 0, gmv: 0, plans: 0 });
  }
  const u = byProduct.get(key);
  u.accounts.add(d2.account); u.advertiser_ids.add(d2.advertiser_id);
  u.orders += d2.orders; u.cost += d2.cost; u.gmv += d2.gmv; u.plans += 1;
}
const uniqueProducts = [...byProduct.values()].map((u) => ({
  product_id: u.product_id,
  product_name: u.product_name,
  accounts: [...u.accounts].filter(Boolean).join(";"),
  advertiser_ids: [...u.advertiser_ids].filter(Boolean).join(";"),
  orders: u.orders,
  cost: Number(u.cost.toFixed(2)),
  gmv: Number(u.gmv.toFixed(2)),
  plans: u.plans,
})).sort((a, b) => b.orders - a.orders || b.cost - a.cost);

const byAccount = new Map();
for (const d2 of details) {
  const key = d2.advertiser_id;
  if (!byAccount.has(key)) byAccount.set(key, { advertiser_id: d2.advertiser_id, account: d2.account, plans: 0, orders: 0, cost: 0, gmv: 0, products: new Set() });
  const a = byAccount.get(key);
  a.plans += 1; a.orders += d2.orders; a.cost += d2.cost; a.gmv += d2.gmv;
  if (d2.product_id) a.products.add(d2.product_id);
}
const accounts = [...byAccount.values()].map((a) => ({
  advertiser_id: a.advertiser_id, account: a.account, plan_rows: a.plans,
  unique_products: a.products.size, orders: a.orders,
  cost: Number(a.cost.toFixed(2)), gmv: Number(a.gmv.toFixed(2)),
})).sort((a, b) => b.orders - a.orders);

const result = {
  date: DATE, startTime, endTime, ebpid: EBPID, generatedAt: new Date().toISOString(),
  summary: { plan_rows: details.length, unique_products: uniqueProducts.length, accounts: accounts.length,
             multi_goods_plans: details.filter((x) => x.goods_len > 1).length },
  accounts, uniqueProducts, details,
};

await fs.mkdir(require_dirname(OUT_JSON), { recursive: true });
await fs.writeFile(OUT_JSON, JSON.stringify(result, null, 2), "utf8");

console.log("RESULT:" + JSON.stringify({ ok: true, outJson: OUT_JSON, summary: result.summary }));
await task.finish({ keep: [] });

function require_dirname(p) {
  const i = Math.max(p.lastIndexOf("/"), p.lastIndexOf("\\"));
  return i >= 0 ? p.slice(0, i) : ".";
}
