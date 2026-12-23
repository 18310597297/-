// 千川「昨天有出单」商品 ID 自动提取
// 依赖：ego lite（ego-browser）+ 已登录的巨量引擎工作台会话
//
// 运行方式（PowerShell）：
//   ego-browser nodejs -e "await import('file:///C:/Users/95339/Desktop/巨量引擎/scripts/fetch_yesterday_order_ids.mjs')"
// 运行方式（Git Bash）：
//   ego-browser nodejs < "/c/Users/95339/Desktop/巨量引擎/scripts/fetch_yesterday_order_ids.mjs"
//
// 输出目录：C:/Users/95339/Desktop/巨量引擎/output

const EBPID = "1879027738074313";
const WORKBENCH_URL = `https://business.oceanengine.com/ebp/account-manage/ecp/bidding/universe/uni?ebpid=${EBPID}`;
const OUT_DIR = "C:/Users/95339/Desktop/巨量引擎/output";
const ACCOUNT_TYPE = 80;
const PAGE_LIMIT = 100;
const MAX_PAGES = 200;

const pad = (n) => String(n).padStart(2, "0");
const now = new Date();
const yStart = new Date(now.getFullYear(), now.getMonth(), now.getDate() - 1);
const yEnd = new Date(now.getFullYear(), now.getMonth(), now.getDate());
const dateStr = `${yStart.getFullYear()}-${pad(yStart.getMonth() + 1)}-${pad(yStart.getDate())}`;
const startTime = String(Math.floor(yStart.getTime() / 1000));
const endTime = String(Math.floor(yEnd.getTime() / 1000));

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

const task = await taskSpace(`千川昨日出单ID ${dateStr}`);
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
  // ignore, handled below
}
if (!user) {
  console.error("❌ 未登录或登录已过期。请在 ego 浏览器中登录巨量引擎工作台后，重新运行本脚本。");
  await task.handOff();
  process.exit(2);
}
console.log(`✅ 已登录：${user.name}（${user.email}），组织 ebpid=${EBPID}`);
console.log(`📅 统计日期：${dateStr}（startTime=${startTime}, endTime=${endTime}）`);

// 2. 拉取计划维度报表（按成交订单数降序；offset 为页码，从 1 开始）
async function fetchPage(pageNo, limit) {
  const r = await page.fetch(`/api/ebp/promotion/ecp/get_roi2_ad_list?ebpid=${EBPID}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ ...BASE_BODY, offset: pageNo, limit }),
    timeout: 60_000,
  });
  const j = JSON.parse(r.body);
  if (j.code !== 0) throw new Error(`接口返回 code=${j.code} msg=${j.msg || ""}`);
  return (j.data && j.data.list) || [];
}

const details = [];
let pageNo = 1;
let stop = false;
while (!stop && pageNo <= MAX_PAGES) {
  const list = await fetchPage(pageNo, PAGE_LIMIT);
  console.log(`  第 ${pageNo} 页：${list.length} 条`);
  for (const it of list) {
    const orders = parseInt((it.metrics && it.metrics.total_pay_order_count_for_roi2) || "0", 10);
    if (orders <= 0) {
      stop = true;
      break;
    }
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
  if (list.length < PAGE_LIMIT) stop = true;
  pageNo++;
}

details.sort((a, b) => b.orders - a.orders || b.cost - a.cost);

// 3. 汇总
const byProduct = new Map();
for (const d of details) {
  const key = d.product_id || `(无商品ID)-${d.ad_id}`;
  if (!byProduct.has(key)) {
    byProduct.set(key, {
      product_id: d.product_id,
      product_name: d.product_name,
      accounts: new Set(),
      advertiser_ids: new Set(),
      orders: 0,
      cost: 0,
      gmv: 0,
      plans: 0,
    });
  }
  const u = byProduct.get(key);
  u.accounts.add(d.account);
  u.advertiser_ids.add(d.advertiser_id);
  u.orders += d.orders;
  u.cost += d.cost;
  u.gmv += d.gmv;
  u.plans += 1;
}
const uniqueProducts = [...byProduct.values()]
  .map((u) => ({
    product_id: u.product_id,
    product_name: u.product_name,
    accounts: [...u.accounts].filter(Boolean).join(";"),
    advertiser_ids: [...u.advertiser_ids].filter(Boolean).join(";"),
    orders: u.orders,
    cost: Number(u.cost.toFixed(2)),
    gmv: Number(u.gmv.toFixed(2)),
    plans: u.plans,
  }))
  .sort((a, b) => b.orders - a.orders || b.cost - a.cost);

const byAccount = new Map();
for (const d of details) {
  const key = d.advertiser_id;
  if (!byAccount.has(key)) {
    byAccount.set(key, { advertiser_id: d.advertiser_id, account: d.account, plans: 0, orders: 0, cost: 0, gmv: 0, products: new Set() });
  }
  const a = byAccount.get(key);
  a.plans += 1;
  a.orders += d.orders;
  a.cost += d.cost;
  a.gmv += d.gmv;
  if (d.product_id) a.products.add(d.product_id);
}
const accounts = [...byAccount.values()]
  .map((a) => ({
    advertiser_id: a.advertiser_id,
    account: a.account,
    plan_rows: a.plans,
    unique_products: a.products.size,
    orders: a.orders,
    cost: Number(a.cost.toFixed(2)),
    gmv: Number(a.gmv.toFixed(2)),
  }))
  .sort((a, b) => b.orders - a.orders);

const multiGoodsPlans = details.filter((d) => d.goods_len > 1).length;

// 4. 写出文件
const fs = await import("node:fs/promises");
await fs.mkdir(OUT_DIR, { recursive: true });

const csvEsc = (v) => {
  const s = v == null ? "" : String(v);
  return /[",\n\r]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
};
const toCsv = (header, rows) =>
  "\uFEFF" + [header.join(","), ...rows.map((r) => r.map(csvEsc).join(","))].join("\r\n");

const detailCsv = toCsv(
  ["商品ID", "商品名称", "账号", "账号ID", "计划ID", "计划名称", "成交订单数", "消耗", "成交金额"],
  details.map((d) => [d.product_id, d.product_name, d.account, d.advertiser_id, d.ad_id, d.ad_name, d.orders, d.cost.toFixed(2), d.gmv.toFixed(2)])
);
const uniqueCsv = toCsv(
  ["商品ID", "商品名称", "账号", "账号ID", "总成交订单数", "总消耗", "总成交金额", "关联计划数"],
  uniqueProducts.map((u) => [u.product_id, u.product_name, u.accounts, u.advertiser_ids, u.orders, u.cost.toFixed(2), u.gmv.toFixed(2), u.plans])
);

const detailPath = `${OUT_DIR}/昨天出单计划明细_${dateStr}.csv`;
const uniquePath = `${OUT_DIR}/昨天出单商品ID_${dateStr}.csv`;
const jsonPath = `${OUT_DIR}/昨天出单数据_${dateStr}.json`;

await fs.writeFile(detailPath, detailCsv, "utf8");
await fs.writeFile(uniquePath, uniqueCsv, "utf8");
await fs.writeFile(
  jsonPath,
  JSON.stringify(
    {
      date: dateStr,
      startTime,
      endTime,
      ebpid: EBPID,
      generatedAt: new Date().toISOString(),
      summary: { plan_rows: details.length, unique_products: uniqueProducts.length, accounts: accounts.length, multi_goods_plans: multiGoodsPlans },
      accounts,
      uniqueProducts,
      details,
    },
    null,
    2
  ),
  "utf8"
);

console.log("");
console.log("════════════════════ 汇总 ════════════════════");
console.log(`日期：${dateStr}`);
console.log(`有出单计划：${details.length} 条`);
console.log(`去重商品 ID：${uniqueProducts.length} 个`);
console.log(`涉及账号：${accounts.length} 个`);
for (const a of accounts) {
  console.log(`  - ${a.account}（${a.advertiser_id}）：${a.plan_rows} 条计划 / ${a.unique_products} 个商品 / ${a.orders} 单 / 消耗 ${a.cost}`);
}
if (multiGoodsPlans > 0) {
  console.log(`⚠️ 有 ${multiGoodsPlans} 条计划的商品数 > 1，接口只返回首个商品 ID（ad_goods_first_id），可能不完整。`);
}
console.log("");
console.log(`已输出：`);
console.log(`  ${uniquePath}`);
console.log(`  ${detailPath}`);
console.log(`  ${jsonPath}`);

await task.finish({ keep: [] });
