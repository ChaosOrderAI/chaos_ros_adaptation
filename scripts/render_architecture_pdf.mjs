import fs from 'fs';
import path from 'path';

// Locate the npx-cached @mermaid-js/mermaid-cli install (provides puppeteer).
// Run scripts/render_architecture_diagrams.sh once if this lookup fails.
function findNpxModules() {
  const base = process.env.HOME + '/.npm/_npx';
  for (const dir of fs.readdirSync(base)) {
    const cand = path.join(base, dir, 'node_modules');
    if (fs.existsSync(path.join(cand, 'puppeteer/lib/puppeteer/puppeteer.js'))) return cand;
  }
  throw new Error('puppeteer not found in ~/.npm/_npx — run scripts/render_architecture_diagrams.sh first');
}
const NMOD = findNpxModules();
const SRC_DIR = '/tmp/mermaid-png';
const OUT_HTML = '/tmp/mermaid-pdf/book.html';
const OUT_PDF = '/home/yunze/chaos_ros_adaptation/docs/assets/architecture/chaos-architecture-diagrams.pdf';

const PAGES = [
  { mmd: '0-overview.mmd', title: '图 0 · 整体框架总览', cap: '单图看全：平台 ↔ MQTT 通信 → 技能层（唯一汇聚点）→ 运行时 → 驱动进程 → 硬件；左侧感知链以 /cmd_vel 汇入同一驱动进程；底部支撑层负责配置、启动与数据采集。' },
  { mmd: '1-layers.mmd', title: '图 1 · 总体分层架构', cap: 'MQTT 与 chaos_agent 是两个平行的顶层来源，都只发 SkillIntent；技能层是唯一允许调用基础功能的层；控制面命令（velocity/stop/lease/ota）绕过技能层直连运行时。' },
  { mmd: '2-sequence.mmd', title: '图 2 · 命令下行与响应链路', cap: '两阶段响应（accepted → result，同 message_id + goal 关联）；网关崩溃后传输层仍能凭缓存重发终态；超时回 RESULT_TIMEOUT 且 execution_state=unknown。' },
  { mmd: '3-slam.mmd', title: '图 3 · Go2 SLAM 感知导航链路', cap: '虚线边框 = vendored 上游（UPSTREAM.txt 纪律）；局部占据图固定在 odom 系不随 map→odom 跳变；base_link 是 Mid-360 内置 IMU 而非机体中心。' },
  { mmd: '4-bringup.mmd', title: '图 4 · 配置 → 启动编排', cap: '规则只写一份（预检与运行时共用同一校验实现）；受管进程非零退出即终止本机 launch；机载 systemd 负责重启，重启不恢复旧租约。' },
  { mmd: '5-deps.mmd', title: '图 5 · 包依赖方向', cap: '依赖单向无回边，由 find_package 强制；chaos_sim / chaos_benchmarks 是可选外围；chaos_time_sync 与传感器链平级、不依赖 chaos_core。' },
];

// Legend entries mirror the classDef palette in the diagrams.
const LEGEND = [
  ['#DBEAFE', '#3B82F6', '通信层 chaos_mqtt'],
  ['#FEF3C7', '#D97706', '技能层 chaos_skill（唯一汇聚点）'],
  ['#D1FAE5', '#059669', '运行时 chaos_runtime / 驱动进程'],
  ['#CFFAFE', '#0891B2', '感知导航链（虚线框 = vendored 上游）'],
  ['#F3E8FF', '#8B5CF6', 'chaos_agent 机载智能体'],
  ['#F1F5F9', '#94A3B8', '支撑层 / 可选外围'],
  ['#1E293B', '#0F172A', '硬件终端 / 外部端'],
];

async function main() {
  const puppeteer = (await import('file://' + NMOD + '/puppeteer/lib/puppeteer/puppeteer.js')).default;
  const browser = await puppeteer.launch({
    args: ['--no-sandbox', '--disable-setuid-sandbox', '--font-render-hinting=none'],
    headless: 'new',
  });
  const page = await browser.newPage();

  // QA-verified 2x PNG exports of the same diagrams; baked pixels dodge the
  // SVG foreignObject rescale-clip bug and print at ~300dpi effective.
  const PNG_DIR = '/home/yunze/chaos_ros_adaptation/docs/assets/architecture';
  const svgs = PAGES.map(p => {
    const name = 'diagram-' + p.mmd.replace(/\.mmd$/, '.png');
    const data = fs.readFileSync(path.join(PNG_DIR, name));
    // PNG dimensions live at bytes 16..24 (IHDR width/height, big-endian)
    const w = data.readUInt32BE(16);
    const h = data.readUInt32BE(20);
    return { svg: null, img: 'data:image/png;base64,' + data.toString('base64'), w, h };
  });

  const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

  const legendHtml = LEGEND.map(([fill, stroke, label]) =>
    `<div class="legend-item"><span class="chip" style="background:${fill};border-color:${stroke}"></span>${esc(label)}</div>`
  ).join('');

  const tocHtml = PAGES.map((p, i) =>
    `<div class="toc-row"><span class="toc-title">${esc(p.title)}</span><span class="toc-dots"></span><span class="toc-page">${i + 2}</span></div>`
  ).join('');

  const pageHtml = PAGES.map((p, i) => {
    const { svg, img, w, h } = svgs[i];
    return `
    <section class="sheet">
      <header>
        <h1>${esc(p.title)}</h1>
        <div class="rule"></div>
      </header>
      <div class="diagram-box">
        <div class="diagram"><img src="${img}" data-nw="${w}" data-nh="${h}"></div>
      </div>
      <footer>
        <p class="caption">${esc(p.cap)}</p>
        <span class="pageno">${i + 2} / ${PAGES.length + 1}</span>
      </footer>
    </section>`;
  }).join('\n');

  const html = `<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<style>
  @page { size: 297mm 210mm; margin: 0; }
  * { margin: 0; padding: 0; box-sizing: border-box; }
  html, body { font-family: "Noto Sans CJK SC", "PingFang SC", sans-serif; color: #1E293B; }
  .sheet {
    width: 297mm; height: 210mm;
    page-break-after: always;
    display: flex; flex-direction: column;
    padding: 14mm 16mm 10mm;
    position: relative;
    overflow: hidden;
  }
  .sheet:last-child { page-break-after: auto; }

  /* cover */
  .cover { justify-content: center; align-items: center; text-align: center; background: linear-gradient(135deg, #F8FAFC 0%, #EEF2FF 55%, #ECFEFF 100%); }
  .cover .brand { font-size: 9pt; letter-spacing: 3px; color: #64748B; text-transform: uppercase; margin-bottom: 6mm; }
  .cover h1 { font-size: 30pt; font-weight: 700; color: #0F172A; margin-bottom: 3mm; }
  .cover .sub { font-size: 11pt; color: #475569; margin-bottom: 12mm; }
  .cover .meta { font-size: 8.5pt; color: #94A3B8; margin-top: 10mm; }
  .legend { display: flex; flex-direction: column; gap: 2.6mm; background: #FFFFFFCC; border: 0.4mm solid #E2E8F0; border-radius: 2mm; padding: 5mm 6mm; width: 128mm; margin: 0 auto; }
  .legend-title { font-size: 8pt; color: #64748B; letter-spacing: 1px; margin-bottom: 1mm; }
  .legend-item { display: flex; align-items: center; gap: 3mm; font-size: 9.5pt; color: #334155; }
  .chip { width: 5mm; height: 3.2mm; border: 0.45mm solid; border-radius: 0.8mm; display: inline-block; flex: none; }
  .toc { margin: 9mm auto 0; width: 128mm; }
  .toc-row { display: flex; align-items: baseline; gap: 2mm; font-size: 9.5pt; color: #334155; padding: 1.1mm 0; }
  .toc-dots { flex: 1; border-bottom: 0.3mm dotted #CBD5E1; transform: translateY(-1mm); }
  .toc-page { color: #64748B; }

  /* diagram pages */
  header h1 { font-size: 15pt; font-weight: 700; color: #0F172A; }
  .rule { height: 0.9mm; width: 34mm; background: linear-gradient(90deg, #D97706, #0891B2); border-radius: 1mm; margin-top: 2.2mm; }
  .diagram-box { flex: 1; display: flex; align-items: center; justify-content: center; min-height: 0; padding: 4mm 0; }
  .diagram { max-width: 100%; max-height: 100%; display: flex; align-items: center; justify-content: center; }
  .diagram img { max-width: 100%; max-height: 100%; object-fit: contain; display: block; }
  footer { display: flex; align-items: flex-end; gap: 8mm; }
  .caption { flex: 1; font-size: 9pt; color: #475569; line-height: 1.55; border-left: 0.9mm solid #CBD5E1; padding-left: 4mm; }
  .pageno { font-size: 8.5pt; color: #94A3B8; flex: none; }
</style>
</head>
<body>
  <section class="sheet cover">
    <div class="brand">CHAOS ROS ADAPTATION</div>
    <h1>架构示意图集</h1>
    <div class="sub">多机器人机载框架 · 重构后 21 包结构 · 2x 高清渲染导出</div>
    <div class="legend">
      <div class="legend-title">颜色语义</div>
      ${legendHtml}
    </div>
    <div class="toc">${tocHtml}</div>
    <div class="meta">绘制 2026-11-27 · 行为契约见 docs/architecture.md · 源文件 docs/architecture-diagram.md</div>
  </section>
${pageHtml}
</body>
</html>`;

  fs.writeFileSync(OUT_HTML, html);

  await page.setContent(html, { waitUntil: 'load' });
  await page.emulateMediaType('print');
  // fit each diagram: scale SVG width/height into the box via CSS aspect-ratio —
  // the svg element keeps intrinsic proportions; enforce explicit sizing here.

  await page.evaluate(() => {
    document.querySelectorAll('.diagram-box').forEach(container => {
      const img = container.querySelector('img');
      if (!img) return;
      const nw = Number(img.dataset.nw), nh = Number(img.dataset.nh);
      const cw = container.clientWidth - 4;
      const ch = container.clientHeight - 4;
      const scale = Math.min(cw / nw, ch / nh);
      img.style.width = Math.floor(nw * scale) + 'px';
      img.style.height = Math.floor(nh * scale) + 'px';
    });
  });

  fs.mkdirSync(path.dirname(OUT_PDF), { recursive: true });
  await page.pdf({
    path: OUT_PDF,
    width: '297mm',
    height: '210mm',
    printBackground: true,
    preferCSSPageSize: true,
    margin: { top: 0, bottom: 0, left: 0, right: 0 },
    pageRanges: '',
  });
  await browser.close();
  console.log('PDF written:', OUT_PDF);
}

main().catch(e => { console.error(e); process.exit(1); });
