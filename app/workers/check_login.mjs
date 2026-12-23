// 登录状态检测 worker —— 检查同一个 ego 浏览器里「千川」与「罗盘」是否都已登录。
// 由 Python 后端调用。参数（globalThis.__ARGS_FILE__）：
//   { "ebpid": "...", "outJson": "<abs>" }
// 输出 outJson：{ qianchuan:{ok,user}, compass:{ok,shop}, checkedAt }
// RESULT: 行给后端解析。
const fs = await import("node:fs/promises");

const argPath = globalThis.__ARGS_FILE__;
if (!argPath) { console.error("ARG_MISSING"); process.exit(64); }
const cfg = JSON.parse(await fs.readFile(argPath, "utf8"));
const EBPID = String(cfg.ebpid || "");
const OUT_JSON = cfg.outJson;
if (!OUT_JSON) { console.error("ARG_INVALID"); process.exit(64); }

const QC_URL = `https://business.oceanengine.com/ebp/account-manage/ecp/bidding/universe/uni?ebpid=${EBPID}`;
const COMPASS_URL = "https://compass.jinritemai.com/shop/merchandise-traffic";

const task = await taskSpace("登录状态检测");
const p1 = task.page("p1");

// 千川
let qianchuan = { ok: false, user: null };
try {
  await p1.goto(QC_URL, { timeout: 45000 });
  await p1.waitForTimeout(2500);
  const r = await p1.fetch("/api/ebp/ebp_info/get_global_info", { timeout: 15000 });
  const j = JSON.parse(r.body);
  if (j && j.code === 0 && j.data && j.data.coreUser) {
    qianchuan = { ok: true, user: j.data.coreUser.name || "" };
  }
} catch (e) {
  qianchuan.error = String(e).slice(0, 160);
}

// 罗盘
let compass = { ok: false, shop: null };
try {
  const p2 = (await task.pages()).find(p => p.label === "p2") || await task.newPage();
  await p2.goto(COMPASS_URL, { timeout: 45000 });
  await p2.waitForTimeout(4000);
  const st = await p2.evaluate(() => {
    const t = document.body.innerText;
    const ok = t.includes("商品卡列表") && !/扫码登录|请登录|验证码/.test(t.slice(0, 400));
    // 店铺名：右侧用户名区域，常见为页头最后一个非空短文本；退化用 shop_info 接口
    return { ok };
  });
  compass.ok = st.ok;
} catch (e) {
  compass.error = String(e).slice(0, 160);
}

const out = { qianchuan, compass, checkedAt: new Date().toISOString() };
await fs.writeFile(OUT_JSON, JSON.stringify(out, null, 2), "utf8");
console.log("RESULT:" + JSON.stringify({ ok: qianchuan.ok && compass.ok, qianchuan: qianchuan.ok, compass: compass.ok, outJson: OUT_JSON }));
await task.finish({ keep: [] });
